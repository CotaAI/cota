"""Tests for Processor (Event-based)."""

from unittest.mock import AsyncMock

import pytest
from cota.channels.events import InboundMessage
from cota.inputs import input_event_id
from cota.processor import Processor
from cota.runtime.pi_bridge import PiBridge
from cota.store import MemoryStore
from cota.message import Message
from cota.dst import DST
from cota.events import UserUtterEvent


@pytest.mark.asyncio
class TestProcessor:
    @pytest.mark.parametrize('recorded', [False, True])
    async def test_terminal_checkpoint_is_not_repeated(self, mock_agent, monkeypatch, recorded):
        store = MemoryStore()
        processor = Processor(mock_agent, store)
        incoming = InboundMessage('test', 'u', 'room', 'question')
        monkeypatch.setattr(PiBridge, 'run', AsyncMock(return_value={'status': 'completed'}))
        if recorded:
            await store.append_conversation_event(incoming.session_key, UserUtterEvent(
                text=incoming.content, event_id=input_event_id(incoming.message_id)))
            store.save_execution = AsyncMock(wraps=store.save_execution)
            assert await processor.handle_recorded_message(incoming) == 'completed'
            assert store.save_execution.await_count == 2  # start and finish
        else:
            store.save = AsyncMock(wraps=store.save)
            assert await processor.handle_inbound_message(incoming) == 'completed'
            assert store.save.await_count == 3  # input, start and finish
        tracker = await store.load(incoming.session_key)
        assert tracker.execution['status'] == 'completed'
        assert tracker.events[-1].type == 'run_finished'

    @pytest.mark.parametrize('group', [False, True])
    async def test_detached_setup_failure_does_not_change_next_save(self, mock_agent, group):
        store = MemoryStore()
        processor = Processor(mock_agent, store)
        message = InboundMessage('test', 'u', 'room', 'question')
        await store.append_conversation_event(message.session_key, UserUtterEvent(
            text=message.content, event_id=input_event_id(message.message_id)))
        processor._create_runtime = AsyncMock(side_effect=RuntimeError('setup failed'))
        with pytest.raises(RuntimeError, match='setup failed'):
            if group:
                await processor.handle_group_message(message, reason='proactive', expected_sequence=1)
            else:
                await processor.handle_recorded_message(message)
        store.save_execution = AsyncMock(side_effect=AssertionError('stale execution checkpoint'))
        store.save = AsyncMock(wraps=store.save)
        observed = Message(session_id='other', text='observe', receiver='other_user')
        assert await processor.handle_message(observed) == 'completed'
        store.save.assert_awaited_once()
        assert (await store.load('other')).latest_user_text() == 'observe'

    async def test_handle_message_records_user_event(self, mock_agent):
        store = MemoryStore()
        mock_agent.store = store
        processor = Processor(agent=mock_agent, store=store)

        msg = Message(
            text="hello",
            sender="user",
            sender_id="u1",
            receiver="bot",
            receiver_id="default_bot",
            session_id="s1",
        )

        await processor.handle_message(msg)

        data = await store.export_session("s1")
        assert data is not None
        events = data["events"]
        user_events = [e for e in events if e["type"] == 'user_utter']
        assert len(user_events) >= 1
        assert user_events[0]["payload"]["text"] == "hello"

    async def test_handle_message_non_bot_receiver(self, mock_agent):
        store = MemoryStore()
        mock_agent.store = store
        processor = Processor(agent=mock_agent, store=store)

        msg = Message(
            text="hello",
            sender="user",
            sender_id="u1",
            receiver="other_user",
            receiver_id="u2",
            session_id="s1",
        )

        await processor.handle_message(msg)

        data = await store.export_session("s1")
        events = data["events"]
        # Should only have user event, no bot events
        assert all(e["type"] != 'bot_utter' for e in events)

    async def test_get_tracker_creates_new(self, mock_agent):
        store = MemoryStore()
        processor = Processor(agent=mock_agent, store=store)

        tracker = await processor.get_tracker("new_session")
        assert tracker.session_id == "new_session"
        assert len(tracker.events) == 0

    async def test_get_tracker_restores(self, mock_agent):
        store = MemoryStore()
        processor = Processor(agent=mock_agent, store=store)

        # Save initial state
        dst = DST(session_id="s1", agent=mock_agent)
        dst.append_event(UserUtterEvent(text="first"))
        await store.save(dst)

        # Retrieve
        tracker = await processor.get_tracker("s1")
        assert tracker.latest_user_text() == "first"
