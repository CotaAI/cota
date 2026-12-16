"""App context through real Application, Pi, Web, and replay boundaries."""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
import websockets

from cota import Application, UserUtterEvent
from cota.app.context import ContextRegistry, ContextRequest
from cota.channels.events import InboundMessage
from cota.executor.tools import ToolPolicy
from cota.inputs import InputConflict, input_event_id
from cota.store import SQLStore
from tests.test_pi_runtime import call
from tests.test_web_app_integration import running_app, guest_conversation, auth, resume, receive_until


def application(agent):
    agent.cleanup = AsyncMock()
    return Application(agent)


async def test_context_tool_is_lazy_scoped_and_traced(mock_agent):
    entry = Path(mock_agent.config_path) / 'app/main.py'
    entry.parent.mkdir()
    entry.write_text('''
async def setup(app):
    app.reads = []
    async def status(ctx):
        app.reads.append(ctx)
        return {'live': app.value}
    app.context.register('cameras', status, description='Current camera state')
''')
    mock_agent._llm_mock.generate_chat.side_effect = [
        {'tool_calls': [call('get_app_context', {'name': 'cameras'})]},
        {'content': 'done'}, {'content': 'again'}]
    async with application(mock_agent) as app:
        assert app.reads == []
        app.value = 'sensor-47'
        page = {'selected': {'id': 'page-69'}, 'user_id': 'spoof'}
        first = await app.submit(user_id='alice', session_id='s', text='status', context=page)
        page['selected']['id'] = 'changed'
        result = await first.wait()
        assert result['receipt']['status'] == 'completed'
        assert 'page-69' not in str(result['messages'])
        [ctx] = app.reads
        assert ctx.input_context['selected']['id'] == 'page-69'
        assert (ctx.user_id, ctx.session_id, ctx.channel, ctx.run_id) == ('alice', 's', 'application', result['receipt']['run_id'])
        with pytest.raises(TypeError):
            ctx.input_context['selected']['id'] = 'other'
        events = await app.store.events('s')
        assert [e['type'] for e in events if e['type'].startswith('tool_')] == ['tool_started', 'tool_result']
        payload = next(e['payload'] for e in events if e['type'] == 'tool_result')
        assert payload['result']['data'] == {'live': 'sensor-47'}
        assert payload['result']['observed_at']
        dst = await app.store.load('s', mock_agent)
        assert 'page-69' not in str(dst.context_messages)
        await (await app.submit(user_id='alice', session_id='s', text='again')).wait()
        initial, follow, following_turn = [m.kwargs for m in mock_agent._llm_mock.generate_chat.await_args_list]
        tool = next(t['function'] for t in initial['tools'] if t['function']['name'] == 'get_app_context')
        assert 'Current camera state' in tool['description']
        assert set(tool['parameters']['properties']) == {'name'}
        assert initial['messages'][0] == following_turn['messages'][0]
        assert 'sensor-47' not in str(initial)
        assert 'sensor-47' in str(follow)
        for turn in (initial, follow):
            assert str(turn['messages']).count('page-69') == 1
        assert 'page-69' not in str(following_turn)
        assert 'sensor-47' not in str(following_turn)
        with pytest.raises(RuntimeError):
            app.context.register('late', AsyncMock(), description='late registration')
    assert not app.context.list()


async def test_group_trigger_cannot_read_private_providers(mock_agent):
    mock_agent.dialogue['mode'] = 'group'
    private, shared = AsyncMock(), AsyncMock(return_value={'online': True})
    app = application(mock_agent)
    app.context.register('private', private, description='private data')
    app.context.register('public', shared, description='shared status', shared=True)
    mock_agent._llm_mock.generate_chat.side_effect = [
        {'tool_calls': [call('get_app_context', {'name': 'public'})]}, {'content': 'online'}]
    async with app:
        await app.submit(user_id='a', session_id='s', text='quiet', context={'page': 'first'})
        submit = await app.submit(user_id='b', session_id='s', text='now', mentioned=True, context={'page': 'second'})
        await app.submit(user_id='c', session_id='s', text='other', context={'page': 'last'})
        await submit.wait()
        ctx = shared.await_args.args[0]
        assert (ctx.scope, ctx.user_id, ctx.input_context['page']) == ('group', 'b', 'second')
        first = mock_agent._llm_mock.generate_chat.await_args_list[0].kwargs
        assert 'private data' not in str(first['tools'])
        assert 'first' not in str(first['messages'][-1]) and 'last' not in str(first['messages'][-1])
        with pytest.raises(ValueError):
            await app.context.read('private', ctx)
        private.assert_not_awaited()


async def test_tool_policy_revocation_and_no_provider_execution(mock_agent):
    source = AsyncMock()
    app = application(mock_agent)
    app.context.register('one', source, description='one')
    async def model(**kwargs):
        if mock_agent._llm_mock.generate_chat.await_count == 1:
            assert 'get_app_context' in str(kwargs['tools'])
            mock_agent.get_tool_registry().set_policy(ToolPolicy(deny=['get_app_context']))
            return {'tool_calls': [call('get_app_context', {'name': 'one'})]}
        assert 'get_app_context' not in str(kwargs.get('tools'))
        return {'content': 'blocked'}
    mock_agent._llm_mock.generate_chat.side_effect = model
    async with app:
        await (await app.submit(user_id='a', session_id='s', text='read')).wait()
        source.assert_not_awaited()
        assert any(e['payload'].get('status') == 'blocked' for e in await app.store.events('s'))


@pytest.mark.parametrize('context', [42, 'page', [], {'bad': {1: 'v'}}, {'bad': float('nan')}, {'bad': '字'*3000}])
def test_invalid_context_not_admitted(context):
    with pytest.raises(ValueError):
        InboundMessage('web', 'a', 's', 'x', context=context)


async def test_provider_errors_are_bounded_and_safe(monkeypatch):
    registry = ContextRegistry()
    ctx = ContextRequest('alice', 's', 'run', 'web', {})
    started = asyncio.Event()
    async def slow(ctx):
        started.set()
        await asyncio.Event().wait()
    registry.register('slow', slow, description='slow')
    with pytest.raises(ValueError, match='Duplicate'):
        registry.register('slow', slow, description='duplicate')
    with pytest.raises(TypeError):
        registry.register('sync', lambda ctx: {}, description='sync')
    registry.register('secret', AsyncMock(side_effect=ValueError('private key')), description='error')
    registry.register('large', AsyncMock(return_value={'value': 'x'*16385}), description='oversize')
    for name in ('secret', 'large'):
        with pytest.raises(ValueError, match='Context read failed') as exc:
            await registry.read(name, ctx)
        assert 'private key' not in str(exc.value)
    task = asyncio.create_task(registry.read('slow', ctx))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    monkeypatch.setattr('cota.app.context.READ_TIMEOUT', .01)
    with pytest.raises(ValueError, match='timed out'):
        await registry.read('slow', ctx)


async def test_sql_recovery_and_idempotence(mock_agent, tmp_path):
    path = str(tmp_path / 'events.sqlite')
    store = SQLStore(db=path)
    event = UserUtterEvent('question', context={'tab': 'frozen-tab', 'flag': True},
        event_id=input_event_id('one'), metadata={'accepted': True, 'channel': 'application',
        'sender': 'user', 'sender_id': 'alice', 'message_id': 'one'})
    await store.append_conversation_event('s', event)
    store.engine.dispose()
    mock_agent.store = SQLStore(db=path)
    try:
        async with application(mock_agent) as app:
            await app._recovery_task
            args = dict(user_id='alice', session_id='s', text='question', message_id='one')
            dup = await app.submit(**args, context={'flag': True, 'tab': 'frozen-tab'})
            assert dup.duplicate
            assert (await dup.wait())['receipt']['status'] == 'completed'
            assert 'frozen-tab' in str(mock_agent._llm_mock.generate_chat.await_args.kwargs['messages'])
            for other in (None, {'flag': 1, 'tab': 'frozen-tab'}, {'tab': 'other'}):
                with pytest.raises(InputConflict):
                    await app.submit(**args, context=other)
            mock_agent._llm_mock.generate_chat.assert_awaited_once()
    finally:
        mock_agent.store.engine.dispose()


async def test_web_http_socket_same_snapshot(tmp_path):
    async def model(**kwargs):
        return {'content': 'ok'}
    async with running_app(tmp_path, model) as server:
        who, sid = await guest_conversation(server)
        url = server.url + f'/api/conversations/{sid}/messages'
        body = {'message_id': 'one', 'text': 'hello', 'context': {'page': 'web-entry'}}
        async with server.http.post(url, headers=auth(who), json=body) as response:
            assert response.status == 202
        async with websockets.connect(server.ws_url) as socket:
            await resume(socket, who, sid)
            await socket.send(json.dumps({'type': 'send', **body}))
            rows = await receive_until(socket, lambda rows: any(r.get('duplicate') for r in rows))
            assert 'web-entry' not in str(rows)
            async with server.http.post(url, headers=auth(who), json={**body, 'context': {'page': 'other'}}) as response:
                assert response.status == 409
            async with server.http.post(url, headers=auth(who), json={**body, 'context': []}) as response:
                assert response.status == 400
        event = await server.store.event_by_id(sid, input_event_id('one'))
        assert event['payload']['context'] == body['context']


async def test_example_runs_through_pi_native_stream_and_debug(tmp_path):
    """The shipped app runs without contacting an external model or a camera."""
    import shutil
    from aiohttp import web
    import yaml

    from cota import Agent
    from cota.debug.inspector import Inspector

    requests = []

    async def serve(request):
        requests.append(await request.json())
        delta = {'role': 'assistant', 'content': 'ok'}
        if len(requests) == 1:
            delta = {'role': 'assistant', 'tool_calls': [{'type': 'function', 'index': 0, 'id': 'read-status',
                'function': {'name': 'get_app_context', 'arguments': '{"name":"status"}'}}]}
        frames = [{'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                  {'choices': [{'index': 0, 'delta': {}, 'finish_reason': 'tool_calls' if 'tool_calls' in delta else 'stop'}]}]
        return web.Response(text=''.join('data: ' + json.dumps(v) + '\n\n' for v in frames) + 'data: [DONE]\n\n',
                            content_type='text/event-stream')

    root = tmp_path / 'example'
    shutil.copytree(Path(__file__).resolve().parents[1] / 'examples/bot-app', root)
    server = web.Application()
    server.router.add_post('/v1/chat/completions', serve)
    runner = web.AppRunner(server)
    await runner.setup()
    try:
        site = web.TCPSite(runner, '127.0.0.1', 0)
        await site.start()
        path = root / 'endpoints.yml'
        config = yaml.safe_load(path.read_text())
        config['llms']['default'].update(key='local-only', model='test',
            apibase=f'http://127.0.0.1:{runner.addresses[0][1]}/v1')
        path.write_text(yaml.safe_dump(config))
        agent = Agent.load_from_path(str(root))
        agent.store.enable_debug_log(str(tmp_path / 'debug.log'))
        try:
            async with Application(agent) as app:
                submission = await app.submit(user_id='alice', session_id='s', text='uptime?', context={'page':'status-page'})
                assert (await submission.wait())['receipt']['status'] == 'completed'
                first, follow = requests
                assert 'status-page' in str(first['messages'][-1]) and 'status-page' not in str(first['messages'][0])
                assert [tool['function']['name'] for tool in first['tools']] == ['get_app_context']
                assert 'uptime_seconds' in str(follow['messages'])
                events = await app.store.events('s')
                start = next(e for e in events if e['type'] == 'tool_started')
                debug = await Inspector(agent, 's').event_view(start['sequence'])
                assert 'status-page' in str(debug['debug'])
        finally:
            agent.store.engine.dispose()
    finally:
        await runner.cleanup()


async def test_scheduled_work_only_exposes_shared_state(mock_agent, tmp_path):
    from tests.scheduler.test_application import enable, finished
    enable(mock_agent, tmp_path)
    private, public = AsyncMock(), AsyncMock(return_value={'count': 3})
    app = Application(mock_agent)
    app.context.register('private', private, description='private data')
    app.context.register('report', public, description='weekly report', shared=True)
    mock_agent._llm_mock.generate_chat.side_effect = [
        {'tool_calls': [call('get_app_context', {'name': 'report'})]}, {'content': 'complete'}]
    try:
        async with app:
            owner = dict(owner='alice', origin_session='s', route=None)
            job = await mock_agent.scheduler.manage('create', **owner, name='weekly', text='report',
                                                    schedule={'type':'at', 'at':'+0.05s'})
            row = await finished(mock_agent.scheduler, owner, job['id'])
            ctx = public.await_args.args[0]
            assert (ctx.scope, ctx.user_id, ctx.session_id) == ('scheduled', 'alice', 'schedule:' + row['id'])
            assert not ctx.input_context
            assert 'private data' not in str(mock_agent._llm_mock.generate_chat.await_args_list[0].kwargs['tools'])
            private.assert_not_awaited()
    finally:
        mock_agent.store.engine.dispose()
