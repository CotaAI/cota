"""Shared committed history, private delivery queues and subscription boundaries."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cota.channels.queue import MessageBus
from cota.channels.web.transport import Connection, WebSocketTransport


def message(sequence, session='room'):
    return {'type': 'message', 'session_id': session, 'sequence': sequence}


def subscriber(cursor, capacity=128):
    return Connection(SimpleNamespace(), managed=True, sessions={'room'},
                      cursors={'room': cursor}, queue=asyncio.Queue(capacity))


def mounted(history, peers):
    transport = WebSocketTransport({}, MessageBus())
    transport.bind(SimpleNamespace(application=SimpleNamespace(history=history),
                                   authorize=AsyncMock(), authenticate=AsyncMock(return_value='alice')))
    transport._connections['room'] = set(peers)
    return transport


def drain(queue):
    return [queue.get_nowait() for _ in range(queue.qsize())]


async def test_one_history_scan_for_mixed_cursors_and_out_of_order_callbacks():
    calls = []

    async def history(session, *, after, until, limit):
        calls.append((session, after, until))
        cursor = min(after + limit, until)
        # The middle page contains only internal events.
        return {'messages': [message(i) for i in (2, 10, 1002, 1003) if after < i <= cursor],
                'cursor': cursor, 'through': until, 'has_more': cursor < until}

    cursors = [0] * 50 + [2, 600, 1002, 1003, 1100]
    peers = [subscriber(cursor) for cursor in cursors]
    transport = mounted(history, peers)
    await transport.publish('room', message(1003))
    await transport.publish('room', message(2))
    for peer, before in zip(peers, cursors):
        assert drain(peer.queue) == [message(i) for i in (2, 10, 1002, 1003) if i > before]
        assert peer.cursors['room'] == max(before, 1003)
    assert calls == [('room', 0, 1003), ('room', 500, 1003), ('room', 1000, 1003)]


async def test_full_subscriber_does_not_block_or_advance_past_lost_messages():
    slow, fast = subscriber(0, 1), subscriber(0)
    history = AsyncMock(return_value={'messages': [message(1), message(2)], 'cursor': 2, 'has_more': False})
    transport = mounted(history, [slow, fast])
    await transport.publish('room', message(2))
    assert transport._connections['room'] == {fast}
    assert drain(fast.queue) == [message(1), message(2)]
    assert slow.cursors.get('room', 0) < 2
    history.assert_awaited_once()


async def test_failed_replay_cannot_transfer_pending_receipts_to_another_room():
    transport = mounted(AsyncMock(), [])

    async def history(user_id, session_id, **kwargs):
        if session_id == 'old':
            await transport.publish('old', {'type': 'receipt', 'session_id': 'old', 'message_id': 'private'})
            raise ValueError('invalid history cursor')
        return {'through': 0, 'has_more': False, 'messages': []}

    transport.service.history = history
    peer = Connection(SimpleNamespace(), user_id='alice')
    with pytest.raises(ValueError, match='cursor'):
        await transport.subscribe(peer, 'old')
    await transport.subscribe(peer, 'new')
    assert drain(peer.queue) == [{'type': 'ready', 'session_id': 'new', 'cursor': 0}]


async def test_unsubscribe_during_sender_authorization_discards_stale_frames():
    entered, resume, sent = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def authorize(user, session):
        entered.set()
        await resume.wait()

    peer = subscriber(0)
    peer.user_id = 'alice'
    peer.socket = SimpleNamespace(send=AsyncMock(side_effect=lambda _: sent.set()), close=AsyncMock())
    peer.queue.put_nowait(message(1))
    peer.queue.put_nowait(message(2))
    transport = mounted(AsyncMock(), [peer])
    transport.service.authorize = authorize
    transport.service.history = AsyncMock(return_value={'through': 2, 'has_more': False, 'messages': []})
    task = asyncio.create_task(transport._send_loop(peer))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        await transport.unsubscribe(peer, 'room')
        resume.set()
        await transport.subscribe(peer, 'room', after=2)
        await asyncio.wait_for(sent.wait(), 1)
        assert '"ready"' in peer.socket.send.await_args_list[0].args[0]
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


async def test_unsubscribe_while_reading_shared_page_preserves_other_subscriptions():
    reading, finish = asyncio.Event(), asyncio.Event()

    async def history(*args, **kwargs):
        reading.set()
        await finish.wait()
        return {'messages': [message(1)], 'cursor': 1, 'has_more': False}

    leaving, staying = subscriber(0), subscriber(0)
    transport = mounted(history, [leaving, staying])
    leaving.enqueue(message(2, 'other'))
    leaving.preview({'type': 'stream', 'session_id': 'room'})
    leaving.preview({'type': 'stream', 'session_id': 'other'})
    sending = asyncio.create_task(transport.publish('room', message(1)))
    try:
        await asyncio.wait_for(reading.wait(), 1)
        await asyncio.wait_for(transport.unsubscribe(leaving, 'room'), 1)
    finally:
        finish.set()
        await sending
    assert drain(leaving.queue) == [message(2, 'other')]
    assert drain(leaving.stream_queue) == [{'type': 'stream', 'session_id': 'other'}]
    assert 'room' not in leaving.cursors
    assert drain(staying.queue) == [message(1)]


@pytest.mark.parametrize('cursor,more', [(0, True), (1, False), (3, False)])
async def test_inconsistent_history_cannot_advance_or_hang_live_peers(cursor, more):
    history = AsyncMock(return_value={'messages': [message(1)], 'cursor': cursor, 'has_more': more})
    behind, current = subscriber(0), subscriber(2)
    transport = mounted(history, [behind, current])
    await asyncio.wait_for(transport.publish('room', message(2)), 1)
    history.assert_awaited_once()
    assert behind.queue.empty() and behind.cursors['room'] == 0
    assert transport._connections['room'] == {current}


async def test_broken_replay_page_does_not_loop_or_announce_ready():
    transport = mounted(AsyncMock(), [])
    peer = Connection(SimpleNamespace(), user_id='alice')
    page = {'through': 2, 'cursor': 0, 'has_more': True, 'messages': []}
    transport.service.history = AsyncMock(side_effect=[page, AssertionError('repeated broken page')])
    with pytest.raises(RuntimeError, match='history'):
        await transport.subscribe(peer, 'room')
    assert peer.queue.empty() and not peer.sessions
    transport.service.history.assert_awaited_once()
