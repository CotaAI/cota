import asyncio
from unittest.mock import AsyncMock

import pytest

from cota.application import Application
from cota.inputs import input_event_id
from cota.store import SQLStore
from tests.integration.test_delivery_application import application
from tests.test_delivery_dispatcher import until


def enable(agent, path):
    agent.scheduler_enabled = True
    agent.config_path = str(path)
    agent.cleanup = AsyncMock()
    agent.store = SQLStore(db=str(path / 'events.sqlite'))


async def finished(scheduler, ctx, job_id):
    async def done():
        rows = (await scheduler.manage('history', **ctx, job_id=job_id))['occurrences']
        return rows and rows[0]['status'] == 'completed'
    await until(done, timeout=10)
    return (await scheduler.manage('history', **ctx, job_id=job_id))['occurrences'][0]


@pytest.mark.parametrize('mode,notify', [('group', True), ('direct', False)])
async def test_timer_enters_application_once_and_delivers_only_by_opt_in(mock_agent, tmp_path, mode, notify):
    enable(mock_agent, tmp_path)
    mock_agent.dialogue['mode'] = mode
    mock_agent.user_memory = AsyncMock()
    sent = []
    async def send(msg):
        sent.append(msg)
    app, configure = application(mock_agent, send)
    await app.start(configure)
    try:
        route = mock_agent.scheduler.route('feishu', 'room', {'thread_id': 't1', 'untrusted': 'ignore'})
        assert route == {'channel': 'feishu', 'scope': 'cli_test', 'chat_id': 'room', 'thread_id': 't1'}
        assert mock_agent.scheduler.route('application', 'room', {}) is None
        ctx = dict(owner='alice', origin_session='feishu:room:t1', route=route)
        job = await mock_agent.scheduler.manage('create', **ctx, schedule={'type': 'at', 'at': '+0.05s'},
                                          text='Make my report', name='daily', notify=notify)
        row = await finished(mock_agent.scheduler, ctx, job['id'])
        sid = row['session_id']
        assert sid == 'schedule:' + row['id']
        assert (await app.receipt(sid, row['id']))['run_id'] == row['run_id']
        event = await app.store.event_by_id(sid, input_event_id(row['id']))
        assert event['payload']['metadata']['schedule']['job_id'] == job['id']
        assert 'Make my report' in event['payload']['text']
        assert not await app.store.events(ctx['origin_session'])
        mock_agent.user_memory.aget_all.assert_not_awaited()
        if notify:
            async def delivered():
                return sent and (await app.delivery_status(sid, sent[0].event_id))['status'] == 'delivered'
            await until(delivered)
            assert [(msg.content, msg.chat_id, msg.metadata['thread_id']) for msg in sent] == [('hello', 'room', 't1')]
            live = await mock_agent.scheduler.manage('history', **ctx, job_id=job['id'])
            assert live['occurrences'][0]['delivery'] == 'delivered'
        else:
            events = await app.store.events(sid)
            reply = next(e for e in events if e['type'] == 'bot_utter')
            assert await app.delivery_status(sid, reply['event_id']) is None
            assert not sent
        with pytest.raises(ValueError, match='schedul'):
            await app.submit(user_id='mallory', session_id=sid, text='forge')
        mock_agent._llm_mock.generate_chat.assert_awaited_once()
    finally:
        await app.close()
        mock_agent.store.engine.dispose()


async def test_generic_startup_does_not_execute_orphaned_scheduled_input(mock_agent, tmp_path):
    from cota.events import UserUtterEvent
    enable(mock_agent, tmp_path)
    sid = 'schedule:orphan'
    await mock_agent.store.append_conversation_event(sid, UserUtterEvent('may have effects',
        event_id=input_event_id('orphan'), metadata={'accepted': True, 'sender_id': 'alice', 'message_id': 'orphan'}))
    try:
        async with Application(mock_agent) as app:
            await app._recovery_task
            assert (await app.receipt(sid, 'orphan'))['status'] == 'recorded'
        mock_agent._llm_mock.generate_chat.assert_not_awaited()
    finally:
        mock_agent.store.engine.dispose()


async def test_chat_creates_job_then_pi_runs_and_only_final_reply_is_notified(mock_agent, tmp_path):
    from cota.channels.events import InboundMessage
    from cota.executor.tools import FunctionTool, ToolPolicy
    from tests.test_pi_runtime import call

    enable(mock_agent, tmp_path)
    registry = mock_agent.get_tool_registry()
    report = AsyncMock(return_value={'result': 'three experiments'})
    registry.register(FunctionTool('ab_report', 'produce report', {'type': 'object', 'properties': {}}, report))
    registry.set_policy(ToolPolicy(allow=['schedule', 'ab_report']))
    args = {'action': 'create', 'name': 'daily', 'text': 'Produce the experiment report',
            'schedule': {'type': 'at', 'at': '+0.2s'}, 'notify': True}
    async def model(**request):
        messages = request['messages']
        offered = {t['function']['name'] for t in request.get('tools', [])}
        if any('Produce the experiment report' in m['content'] for m in messages if m['role'] == 'user'):
            assert 'schedule' not in offered
            if messages[-1]['role'] != 'tool':
                return {'content': 'Looking it up', 'tool_calls': [call('ab_report', {})]}
            return {'content': 'Three experiments reported.'}
        assert 'schedule' in offered
        return {'content': 'Scheduled.'} if messages[-1]['role'] == 'tool' else {'tool_calls': [call('schedule', args)]}
    mock_agent._llm_mock.generate_chat.side_effect = model
    send = AsyncMock()
    app, configure = application(mock_agent, send)
    await app.start(configure)
    try:
        await (await app.submit_message(InboundMessage('feishu', 'alice', 'room', 'Send me the report later'))).wait()
        ctx = dict(owner='alice', origin_session='feishu:room')
        async def complete():
            rows = (await mock_agent.scheduler.manage('history', **ctx))['occurrences']
            return rows and rows[0]['status'] == 'completed'
        await until(complete, timeout=10)
        row, = (await mock_agent.scheduler.manage('history', **ctx))['occurrences']
        sid = row['session_id']
        async def delivered():
            return await app.store.delivery_summary(sid) == 'delivered'
        await until(delivered)
        assert [c.args[0].content for c in send.await_args_list if c.args[0].session_id == sid] == ['Three experiments reported.']
        assert 'Looking it up' in [e['payload']['text'] for e in await app.store.events(sid) if e['type'] == 'bot_utter']
        assert row['reply_preview'] == 'Three experiments reported.'
        report.assert_awaited_once()
    finally:
        await app.close()
        mock_agent.store.engine.dispose()


@pytest.mark.parametrize('phase', ['accepted', 'started', 'completed'])
async def test_restart_reconciles_scheduled_input_without_repeating_effects(mock_agent, tmp_path, phase):
    from cota.events import Event, UserUtterEvent
    from datetime import datetime, timezone
    enable(mock_agent, tmp_path)
    sid, oid = 'schedule:recovery', 'recovery'
    source = {'job_id': 'job', 'origin_session': 'room', 'scheduled_at': 1000}
    content = 'check\n\n计划执行时间：' + datetime.fromtimestamp(1000, timezone.utc).isoformat()
    eid = input_event_id(oid)
    await mock_agent.store.append_conversation_event(sid, UserUtterEvent(content, event_id=eid, metadata={
        'sender': 'user', 'sender_id': 'alice', 'message_id': oid, 'accepted': True, 'schedule': source}))
    if phase != 'accepted':
        tracker = await mock_agent.store.load(sid)
        tracker.append_event(Event('run_started', {'input_event_id': eid}, run_id='existing'))
        if phase == 'completed':
            tracker.append_event(Event('run_finished', {'status': 'completed'}))
        await mock_agent.store.save(tracker)
    job = dict(id='job', owner='alice', origin_session='room', text='check', schedule={}, route=None)
    try:
        async with Application(mock_agent) as app:
            result = await app.scheduled_runs.dispatch(job, {'id': oid, 'session_id': sid,
                                                            'scheduled_at': 1000, 'recovering': True})
            assert result['status'] == ('interrupted' if phase == 'started' else 'completed')
            assert mock_agent._llm_mock.generate_chat.await_count == (1 if phase == 'accepted' else 0)
            if phase != 'accepted':
                assert result['run_id'] == 'existing'
    finally:
        mock_agent.store.engine.dispose()


async def test_scheduled_namespace_is_private_on_web_and_legacy_processor(mock_agent):
    from cota.channels.web.service import WebService
    from cota.processor import Processor
    mock_agent.cleanup = AsyncMock()
    async with Application(mock_agent) as app:
        web = WebService(app, access=AsyncMock())
        with pytest.raises(PermissionError, match='[Ss]cheduled'):
            await web.history('alice', 'Schedule:test')
        with pytest.raises(ValueError, match='schedul'):
            await Processor(mock_agent, app.store).handle_session('Schedule:test')


async def test_saturated_runner_retries_only_admission_with_same_identity(mock_agent, tmp_path):
    enable(mock_agent, tmp_path)
    entered, release = asyncio.Event(), asyncio.Event()
    async def model(**request):
        entered.set()
        await release.wait()
        return {'content': 'ready'}
    mock_agent._llm_mock.generate_chat.side_effect = model
    job = dict(id='job', owner='alice', origin_session='room', text='prepare', schedule={}, route=None)
    occ = dict(id='one', session_id='schedule:one', scheduled_at=1000, recovering=False)
    try:
        async with Application(mock_agent, max_pending=1) as app:
            busy = await app.submit(user_id='bob', session_id='busy', text='interactive')
            await asyncio.wait_for(entered.wait(), 5)
            assert (await app.scheduled_runs.dispatch(job, occ)) == {'status': 'retry'}
            assert await app.receipt('schedule:one', 'one') is None
            release.set()
            await busy.wait()
            first = await app.scheduled_runs.dispatch(job, occ)
            assert first['status'] == 'completed'
            assert await app.scheduled_runs.dispatch(job, {**occ, 'recovering': True}) == first
            assert mock_agent._llm_mock.generate_chat.await_count == 2
    finally:
        release.set()
        mock_agent.store.engine.dispose()


async def test_recovery_does_not_repeat_work_lost_with_memory_store(mock_agent):
    mock_agent.cleanup = AsyncMock()
    mock_agent.scheduler_enabled = True
    async with Application(mock_agent) as app:
        result = await app.scheduled_runs.dispatch({'route': None}, {
            'id': 'lost', 'session_id': 'schedule:lost', 'scheduled_at': 1000, 'recovering': True})
        assert result == {'status': 'interrupted', 'error': 'execution_state_unknown'}
        mock_agent._llm_mock.generate_chat.assert_not_awaited()


async def test_service_owns_scheduler_and_initializes_agent_once(mock_agent, tmp_path):
    from cota.server import create_app
    enable(mock_agent, tmp_path)
    mock_agent.async_setup = AsyncMock()
    server = create_app(mock_agent)
    listeners = {item.event: item.listener for item in server._future_listeners
                 if item.listener.__name__ in ('start', 'stop')}
    loop = asyncio.get_running_loop()
    try:
        await listeners['before_server_start'](server, loop)
        assert mock_agent.scheduler is server.ctx.application.scheduled_runs
        mock_agent.async_setup.assert_awaited_once()
    finally:
        await listeners['before_server_stop'](server, loop)
        mock_agent.store.engine.dispose()
    assert mock_agent.scheduler is None


async def test_second_application_cannot_close_the_running_bots_resources(mock_agent, tmp_path):
    enable(mock_agent, tmp_path)
    mock_agent.async_setup = AsyncMock()
    async with Application(mock_agent) as first:
        second = Application(mock_agent)
        with pytest.raises(RuntimeError, match='Scheduler already running'):
            await second.start()
        mock_agent.cleanup.assert_not_awaited()
        mock_agent.async_setup.assert_awaited_once()
        assert mock_agent.scheduler is first.scheduled_runs
    mock_agent.cleanup.assert_awaited_once()
    mock_agent.store.engine.dispose()
