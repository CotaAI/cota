"""Interactive and scheduled shell work use the same runtime owner."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cota.executor import scheduler

from cota.cli import shell as cli
from cota.channels.cmdline import CmdlineChannel
from cota.channels.queue import MessageBus


async def test_empty_shell_never_starts_legacy_scheduler(tmp_path, monkeypatch):
    factory = Mock(side_effect=AssertionError("no legacy jobs"))
    monkeypatch.setattr(scheduler, 'SchedulerService', factory)
    async with cli._legacy_reminders(str(tmp_path), message_bus=MessageBus()):
        factory.assert_not_called()


async def test_shell_scheduler_preserves_owner_and_session_without_direct_execution(tmp_path, monkeypatch):
    bus = MessageBus()
    previous = object()
    monkeypatch.setattr(scheduler, '_scheduler_service', previous)
    path = str(tmp_path / 'scheduler_jobs.json')
    writer = scheduler.SchedulerService(store_path=path)
    job = await writer.add_job('reminder', {'type': 'at', 'at': '+1h'}, {'text': 'hello'},
                               session_id='cmdline:one', user_id='alice')
    with pytest.raises(RuntimeError, match='terminal failed'):
        async with cli._legacy_reminders(str(tmp_path), message_bus=bus):
            service = scheduler.get_scheduler_service()
            assert await service.trigger_job(job.id)
            inbound = await asyncio.wait_for(bus.consume_inbound(), 1)
            raise RuntimeError('terminal failed')
    assert scheduler.get_scheduler_service() is previous
    assert not (await service.get_status())['running']
    assert inbound.channel == 'cmdline' and inbound.metadata['source'] == 'scheduler'
    assert inbound.sender_id == 'alice' and inbound.session_key == 'cmdline:one'
    assert inbound.content == '[定时提醒] hello'


async def test_enabled_shell_admits_terminal_input_through_application(mock_agent, tmp_path, monkeypatch):
    mock_agent.scheduler_enabled = True
    mock_agent.cleanup = AsyncMock()
    mock_agent.async_setup = AsyncMock()
    monkeypatch.setattr(cli.Agent, 'load_from_path', lambda **kwargs: mock_agent)
    (tmp_path / 'scheduler_jobs.json').write_text('{}')
    legacy = Mock(side_effect=AssertionError("chat scheduling takes precedence"))
    monkeypatch.setattr(scheduler, 'SchedulerService', legacy)

    session_ids = []
    replies = []
    delivered = asyncio.Event()

    async def read_input(terminal):
        if not session_ids:
            session_ids.append(terminal.session_key)
            return 'hello' if terminal.context else '/stop'
        await delivered.wait()
        return '/stop'

    async def receive_reply(terminal, message):
        replies.append(message)
        delivered.set()

    monkeypatch.setattr(CmdlineChannel, '_read_input', read_input)
    monkeypatch.setattr(CmdlineChannel, 'send', receive_reply)
    await asyncio.wait_for(cli.shell(SimpleNamespace(config=str(tmp_path), debug=False)), 10)

    legacy.assert_not_called()
    assert [(reply.session_id, reply.content) for reply in replies] == [(session_ids[0], 'hello')]
    events = await mock_agent.store.events(session_ids[0])
    [message] = [e['payload'] for e in events if e['type'] == 'user_utter']
    assert message['metadata']['accepted'] is True
    assert message['metadata']['sender_id'] == 'default_user'
    assert message['metadata']['channel'] == 'cmdline'
    assert message['metadata']['chat_id'] == session_ids[0].removeprefix('cmdline:')
    mock_agent.async_setup.assert_awaited_once()
    mock_agent.cleanup.assert_awaited_once()


async def test_scheduled_shell_reopens_the_same_personal_conversation(mock_agent, tmp_path, monkeypatch, capsys):
    mock_agent.scheduler_enabled = True
    mock_agent.cleanup = AsyncMock()
    monkeypatch.setattr(cli.Agent, 'load_from_path', lambda **kwargs: mock_agent)
    sessions = []

    async def exit_terminal(terminal):
        sessions.append(terminal.session_key)
        return '/stop'

    monkeypatch.setattr(CmdlineChannel, '_read_input', exit_terminal)
    for _ in range(2):
        await cli.shell(SimpleNamespace(config=str(tmp_path), debug=False))

    assert sessions[0] == sessions[1]
    assert '终端不支持定时任务主动通知' in capsys.readouterr().err
