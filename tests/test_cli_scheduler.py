"""Interactive and scheduled shell work use the same runtime owner."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from cota import __main__ as cli
from cota.channels.cmdline import CmdlineChannel
from cota.channels.queue import MessageBus


async def test_shell_scheduler_preserves_owner_and_session_without_direct_execution(tmp_path, monkeypatch):
    bus = MessageBus()
    saved = {}
    service = SimpleNamespace(start=AsyncMock(), list_jobs=AsyncMock(return_value=[]))
    service.set_callback = lambda fn: saved.update(callback=fn)
    monkeypatch.setattr('cota.executor.scheduler.SchedulerService', lambda **kwargs: service)
    monkeypatch.setattr('cota.executor.scheduler.set_scheduler_service', lambda _: None)
    agent = SimpleNamespace(create_processor=lambda: (_ for _ in ()).throw(AssertionError('must enqueue')))
    await cli._start_scheduler(agent, str(tmp_path), message_bus=bus)
    await saved['callback'](SimpleNamespace(id='job', name='reminder', session_id='cmdline:one',
                                           user_id='alice', payload={'text': 'hello'}))
    inbound = await bus.consume_inbound()
    assert inbound.channel == 'cmdline' and inbound.metadata['source'] == 'scheduler'
    assert inbound.sender_id == 'alice' and inbound.session_key == 'cmdline:one'
    assert inbound.content == '[定时提醒] hello'


async def test_enabled_shell_admits_terminal_input_through_application(mock_agent, tmp_path, monkeypatch):
    mock_agent.scheduler_enabled = True
    mock_agent.cleanup = AsyncMock()
    mock_agent.async_setup = AsyncMock()
    monkeypatch.setattr(cli.Agent, 'load_from_path', lambda **kwargs: mock_agent)
    legacy = AsyncMock(return_value=None)
    monkeypatch.setattr(cli, '_start_scheduler', legacy)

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

    legacy.assert_not_awaited()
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
