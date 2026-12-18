"""Delivery consumes the persisted destination of each committed send_message reply."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cota.channels.events import InboundMessage
from cota.channels.queue import MessageBus
from cota.dst import DST
from cota.events import BotUtterEvent, Event, UserUtterEvent
from cota.inputs import input_event_id
from cota.message import Message
from cota.processor import Processor
from cota.runtime.pi_runtime import PiAgentRuntime
from cota.store import MemoryStore, SQLStore
from tests.integration.test_delivery_application import application
from tests.test_delivery_dispatcher import until


ROOM_ROUTE = {'channel': 'feishu', 'scope': 'cli_test', 'chat_id': 'room'}
SEND_METADATA = {'source': 'tool', 'send_target': {'chat_id': 'alice'},
                 'channel_metadata': {'thread_id': 'private-topic'}}


async def mixed_replies(runtime):
    dst = runtime.dst
    trigger_id = dst.latest_user_event.event_id
    dst.append_event(Event('run_started', {'input_event_id': trigger_id}, run_id='run'))
    tool = Event('tool_started', {'tool_call_id': 'call', 'tool': 'send_message',
                                  'arguments': {'text': 'private message'}}, run_id='run')
    dst.append_event(tool)
    # Tool starts can already be on disk when the utterance is committed.
    await runtime.checkpoint()
    dst.append_event(BotUtterEvent('private message', metadata=SEND_METADATA, tool_event_id=tool.event_id,
                                   run_id='run'))
    dst.append_event(BotUtterEvent('room reply', metadata=dst.reply_metadata('model')))
    dst.append_event(Event('run_finished', {'status': 'completed'}))
    await runtime.checkpoint()


def inbound():
    return InboundMessage('feishu', 'alice', 'room', 'hello', message_id='input1',
                          session_key_override='conversation', metadata={'thread_id': 'room-topic'})


async def test_reopen_delivers_each_reply_to_its_committed_destination(mock_agent, monkeypatch, tmp_path):
    db = str(tmp_path / 'deliveries.db')
    first = SQLStore(db=db)
    monkeypatch.setattr(PiAgentRuntime, 'run', mixed_replies)
    incoming = inbound()
    processor = Processor(mock_agent, first)
    processor.set_delivery_target(ROOM_ROUTE)
    await processor.handle_inbound_message(incoming)
    facts = [e for e in await first.history('conversation') if e['type'] == 'bot_utter']
    first.engine.dispose()

    mock_agent.store = SQLStore(db=db)
    mock_agent.cleanup = AsyncMock()
    run_again = AsyncMock(side_effect=AssertionError('delivery must not restart the turn'))
    monkeypatch.setattr(PiAgentRuntime, 'run', run_again)
    send = AsyncMock()
    app, configure = application(mock_agent, send)
    await app.start(configure)
    try:
        duplicate = await app.submit_message(incoming)
        assert duplicate.duplicate
        await duplicate.wait()
        async def delivered():
            return await app.store.delivery_summary('conversation') == 'delivered'
        await until(delivered)
        by_event = {call.args[0].event_id: call.args[0] for call in send.await_args_list}
        for fact, expected_chat in zip(facts, ('alice', 'room'), strict=True):
            row = await app.delivery_status('conversation', fact['event_id'])
            assert {k: row[k] for k in ROOM_ROUTE} == {**ROOM_ROUTE, 'chat_id': expected_chat}
            message = by_event[fact['event_id']]
            assert (message.channel, message.chat_id, message.content) == (
                'feishu', expected_chat, fact['payload']['text'])
            assert message.metadata == fact['payload']['metadata']
            assert message.sequence == fact['sequence']
        assert send.await_count == 2
        run_again.assert_not_awaited()
    finally:
        await app.close()
        mock_agent.store.engine.dispose()


@pytest.mark.parametrize('entry', ['bus', 'recorded', 'group', 'legacy', 'callback'])
async def test_volatile_destinations_follow_committed_reply(mock_agent, monkeypatch, entry):
    monkeypatch.setattr(PiAgentRuntime, 'run', mixed_replies)
    bus, store = MessageBus(), MemoryStore()
    processor = Processor(mock_agent, store, bus)
    incoming = inbound()
    route = incoming.chat_id
    if entry == 'legacy':
        channel = SimpleNamespace(send_response=AsyncMock())
        await processor.handle_message(Message(text='go', session_id='conversation', receiver='bot',
                                               metadata=incoming.metadata), channel)
        messages = [(chat, msg['metadata']) for chat, msg in (c.args for c in channel.send_response.await_args_list)]
        route = 'conversation'
    elif entry == 'callback':
        callback = AsyncMock()
        processor.set_channel_callback(callback)
        await processor.handle_inbound_message(incoming)
        assert [c.args[0]['metadata'] for c in callback.await_args_list] == [
            SEND_METADATA, {'source': 'model', 'channel_metadata': incoming.metadata}]
        assert bus.outbound_size == 0
        return
    else:
        if entry == 'bus':
            await processor.handle_inbound_message(incoming)
        else:
            await store.append_conversation_event(incoming.session_key, UserUtterEvent(
                'go', event_id=input_event_id(incoming.message_id),
                metadata={'channel_metadata': incoming.metadata}))
            if entry == 'recorded':
                await processor.handle_recorded_message(incoming)
            else:
                mock_agent.dialogue['mode'] = 'group'
                await processor.handle_group_message(incoming, reason='mention')
        assert bus.outbound_size == 2
        sent = [await bus.consume_outbound() for _ in range(2)]
        assert all(m.channel == 'feishu' and m.session_id == 'conversation' for m in sent)
        messages = [(m.chat_id, m.metadata) for m in sent]
    assert messages == [('alice', SEND_METADATA), (route, {'source': 'model', 'channel_metadata': incoming.metadata})]


@pytest.mark.parametrize('session,tool', [('conversation', 'other_tool'), ('schedule:occurrence', 'send_message')])
async def test_other_tools_and_scheduled_runs_keep_bound_chat(session, tool):
    store = MemoryStore()
    dst = DST(session, None)
    dst.append_event(Event('run_started', {}, run_id='run'))
    owner = Event('tool_started', {'tool_call_id': 'call', 'tool': tool, 'arguments': {}}, run_id='run')
    dst.append_event(owner)
    dst.append_event(BotUtterEvent('reply', metadata=SEND_METADATA, tool_event_id=owner.event_id, run_id='run'))
    await store.save(dst, delivery_target=ROOM_ROUTE)
    assert (await store.delivery(session, dst.events[-1].event_id))['chat_id'] == 'room'


@pytest.mark.parametrize('target', [
    {'chat_id': 'alice', 'channel': 'elsewhere'}, {'chat_id': 'alice', 'scope': 'other-account'},
    {'chat_id': 1}, {'chat_id': '  '}, {'chat_id': 'x' * 256},
])
async def test_invalid_tool_route_cannot_commit_a_delivery(target):
    store = MemoryStore()
    dst = DST('conversation', None)
    dst.append_event(Event('run_started', {}, run_id='run'))
    owner = Event('tool_started', {'tool_call_id': 'call', 'tool': 'send_message', 'arguments': {}}, run_id='run')
    dst.append_event(owner)
    await store.save(dst, delivery_target=ROOM_ROUTE)
    reply = BotUtterEvent('reply', metadata={'source': 'tool', 'send_target': target},
                          tool_event_id=owner.event_id, run_id='run')
    dst.append_event(reply)
    with pytest.raises(ValueError):
        await store.save(dst, delivery_target=ROOM_ROUTE)
    assert await store.event_by_id('conversation', reply.event_id) is None
    assert await store.delivery('conversation', reply.event_id) is None


async def test_scheduled_delivery_uses_only_its_recorded_thread():
    from cota.channels.delivery import DeliveryDispatcher

    store = MemoryStore()
    sid = 'schedule:occurrence'
    dst = DST(sid, None)
    dst.append_event(UserUtterEvent('report', event_id=input_event_id('occurrence'),
        metadata={'schedule': {'route': {**ROOM_ROUTE, 'thread_id': 'scheduled-topic'}}}))
    dst.append_event(Event('run_started', {}, run_id='run'))
    owner = Event('tool_started', {'tool_call_id': 'call', 'tool': 'send_message', 'arguments': {}}, run_id='run')
    dst.append_event(owner)
    reply = BotUtterEvent('report', metadata=SEND_METADATA, tool_event_id=owner.event_id, run_id='run')
    dst.append_event(reply)
    await store.save(dst, delivery_target=ROOM_ROUTE)
    channel = SimpleNamespace(send=AsyncMock())
    dispatcher = DeliveryDispatcher(store, {'feishu': channel})
    row = await store.delivery(sid, reply.event_id)
    await dispatcher._send(row, channel)
    sent = channel.send.await_args.args[0]
    assert sent.chat_id == 'room'
    assert sent.metadata['thread_id'] == 'scheduled-topic'
    assert 'send_target' not in sent.metadata
    assert 'private-topic' not in str(sent.metadata)


@pytest.mark.parametrize('transport', ['outbox', 'bus'])
async def test_declared_attachments_reach_plugin_without_legacy_flag(transport):
    from cota.channels.delivery import DeliveryDispatcher
    from cota.channels.events import OutboundMessage
    from cota.channels.manager import ChannelManager

    store = MemoryStore()
    dst = DST('conversation', None)
    file = {'id': 'f_' + 'a' * 32, 'name': 'photo.png', 'mime_type': 'image/png', 'size': 10}
    dst.append_event(Event('run_started', {}, run_id='run'))
    owner = Event('tool_started', {'tool_call_id': 'call', 'tool': 'send_message', 'arguments': {}}, run_id='run')
    dst.append_event(owner)
    reply = BotUtterEvent('photo', metadata={'source': 'tool'}, attachments=[file],
                          tool_event_id=owner.event_id, run_id='run')
    dst.append_event(reply)
    await store.save(dst, delivery_target=ROOM_ROUTE)
    channel = SimpleNamespace(send=AsyncMock(), supports_attachments=False)
    if transport == 'outbox':
        worker = DeliveryDispatcher(store, {'feishu': channel})
        await worker._send(await store.delivery('conversation', reply.event_id), channel)
    else:
        manager = ChannelManager({}, MessageBus(), store)
        message = OutboundMessage('feishu', 'room', 'photo', attachments=[file],
                                  event_id=reply.event_id, session_id='conversation', metadata=reply.metadata)
        sent = asyncio.Event()
        channel.send.side_effect = lambda _: sent.set()
        channel.start, channel.stop = AsyncMock(), AsyncMock()
        manager.channels['feishu'] = channel
        await manager.start_all()
        try:
            await manager.bus.publish_outbound(message)
            await asyncio.wait_for(sent.wait(), 1)
        finally:
            await manager.stop_all()
    channel.send.assert_awaited_once()
    assert channel.send.await_args.args[0].attachments == [file]


@pytest.mark.parametrize('mode', ['direct', 'group'])
@pytest.mark.parametrize('changed_account', [True, False])
async def test_late_retry_uses_original_channel_account_and_room(mock_agent, monkeypatch, mode, changed_account):
    from dataclasses import replace
    from tests.integration.test_delivery_application import channel

    mock_agent.dialogue['mode'] = mode
    mock_agent.cleanup = AsyncMock()
    first_send = AsyncMock()
    wrong_send = AsyncMock()
    app, configure = application(mock_agent, first_send)
    await app.start(configure)
    try:
        incoming = replace(inbound(), mentioned=True)
        owner = app.group if mode == 'group' else app
        with monkeypatch.context() as delayed:
            delayed.setattr(owner, '_execute', AsyncMock(return_value='recorded'))
            assert (await (await app.submit_message(incoming)).wait())['receipt']['status'] == 'recorded'
        channels = app.runner.channel_manager.channels
        channels['other'] = channel(wrong_send, 'other-account')
        if changed_account:
            channels['feishu'] = channel(wrong_send, 'replacement-account')
        expected_channel = None if changed_account else channels['feishu']

        async def run(runtime):
            assert runtime.channel_lookup('feishu') is expected_channel
            await mixed_replies(runtime)
        monkeypatch.setattr(PiAgentRuntime, 'run', run)
        redelivery = replace(incoming, channel='other', chat_id='intruder', metadata={'thread_id': 'intruder-topic'})
        duplicate = await app.submit_message(redelivery)
        result = await duplicate.wait()
        assert duplicate.duplicate and result['receipt']['status'] == 'completed'
        for message in (msg for msg in result['messages'] if msg['role'] == 'bot'):
            row = await app.delivery_status('conversation', message['event_id'])
            expected_chat = 'alice' if message['text'] == 'private message' else 'room'
            assert {k: row[k] for k in ROOM_ROUTE} == {**ROOM_ROUTE, 'chat_id': expected_chat}
    finally:
        await app.close()
    wrong_send.assert_not_awaited()
    assert first_send.await_count == (0 if changed_account else 2)


async def test_scheduled_turn_cannot_consult_replacement_account(mock_agent, monkeypatch):
    from dataclasses import replace

    mock_agent.cleanup = AsyncMock()
    app, configure = application(mock_agent, AsyncMock(), scope='replacement-account')
    await app.start(configure)
    try:
        async def run(runtime):
            assert runtime.channel_lookup('feishu') is None
            await mixed_replies(runtime)
        monkeypatch.setattr(PiAgentRuntime, 'run', run)
        incoming = replace(inbound(), channel='application', chat_id='schedule:input1',
                           session_key_override='schedule:input1')
        result = await (await app._admit(incoming, schedule={'route': ROOM_ROUTE})).wait()
        assert result['receipt']['status'] == 'completed'
        for message in (msg for msg in result['messages'] if msg['role'] == 'bot'):
            row = await app.delivery_status(incoming.session_key, message['event_id'])
            assert {k: row[k] for k in ROOM_ROUTE} == ROOM_ROUTE
    finally:
        await app.close()
