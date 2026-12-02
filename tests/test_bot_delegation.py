"""Professional Bots own their traces, policies and results across a real Pi boundary."""
import asyncio
from contextlib import asynccontextmanager
import json
from types import SimpleNamespace

from aiohttp import ClientSession, web
import pytest
import yaml

from cota.agent import Agent
from cota.annotation_cli import _run as annotate
from cota.application import Application
from cota.debug.inspector import Inspector
from cota.debug.server import DebugServer
from cota.message import Message
from cota.store import MemoryStore, SQLStore


def reply(text):
    return {'role': 'assistant', 'content': text}


def call(name, arguments, id=None):
    return {'role': 'assistant', 'tool_calls': [{'index': 0, 'id': id or name, 'type': 'function',
        'function': {'name': name, 'arguments': json.dumps(arguments)}}]}


def sse(delta):
    reason = 'tool_calls' if 'tool_calls' in delta else 'stop'
    frames = [{'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
              {'choices': [{'index': 0, 'delta': {}, 'finish_reason': reason}]}]
    return web.Response(text=''.join('data: ' + json.dumps(frame) + '\n\n' for frame in frames)
                        + 'data: [DONE]\n\n', content_type='text/event-stream')


def make_bots(root, url, *, timeout=15, embedded=False, version='v1'):
    parent = root / 'parent'
    bindings = parent / 'bots'
    bindings.mkdir(parents=True)
    child = bindings / 'verify_video_experiment' if embedded else root / 'video'
    child.mkdir()
    if not embedded:
        (bindings / 'verify_video_experiment.yml').write_text('path: ../../video\n', encoding='utf-8')
    for directory, model in ((parent, 'parent-model'), (child, 'video-model')):
        (directory / 'endpoints.yml').write_text(yaml.safe_dump({'llms': {'default': {
            'type': 'openai', 'key': 'local-only', 'apibase': url, 'model': model,
            'context_window': 65536}}}), encoding='utf-8')
    (parent / 'agent.yml').write_text(yaml.safe_dump({
        'deploy': 'service', 'environment': {'type': 'none'},
    }), encoding='utf-8')
    (child / 'agent.yml').write_text(yaml.safe_dump({
        'system': {'name': 'Video specialist', 'description': 'Verify a Video experiment',
                   **({'version': version} if version else {})},
        'deploy': 'service', 'environment': {'type': 'none'}, 'dialogue': {'run_timeout_seconds': timeout},
    }), encoding='utf-8')
    (child / 'skills' / 'video').mkdir(parents=True)
    (child / 'skills' / 'video' / 'SKILL.md').write_text(
        '---\nname: video\ndescription: Verify Video evidence\n---\nRead the cited snapshot.', encoding='utf-8')
    (child / 'policy').mkdir()
    (child / 'policy' / 'POLICY.md').write_text(
        '---\nname: video\ndescription: Verification\n---\n## video-policy\n- User: 核验 BR 实验\n'
        '- Bot:\n  - Skills: video\n  - Thought: 专业规则：区分配置与线上生效。\n', encoding='utf-8')
    return parent, child


@asynccontextmanager
async def local_model(handler):
    server = web.Application()
    server.router.add_post('/v1/chat/completions', handler)
    runner = web.AppRunner(server)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    try:
        yield f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}/v1'
    finally:
        await runner.cleanup()


@pytest.mark.parametrize('backend', ['memory', 'sqlite'])
async def test_delegation_live_trace_policy_and_repeat_isolation(tmp_path, backend):
    entered, release = asyncio.Event(), asyncio.Event()
    requests = []

    async def serve(request):
        body = await request.json()
        requests.append(body)
        messages = body['messages']
        outputs = [m['content'] for m in messages if m['role'] == 'tool']
        tools = {t['function']['name']: t['function'] for t in body.get('tools', [])}
        if body['model'] == 'parent-model':
            assert 'policy_guidance' not in tools
            assert tools['verify_video_experiment']['description'] == 'Verify a Video experiment'
            assert '专业规则' not in str(messages)
            return sse(reply('主 Bot 最终回复') if len(outputs) >= len([m for m in messages if m['role'] == 'user'])
                       else call('verify_video_experiment', {'task': '核验 BR 实验'}))
        assert 'verify_video_experiment' not in tools and 'send_message' not in tools
        assert '父对话私有信息' not in str(messages)
        if not outputs:
            assert 'policy_guidance' in tools and 'read' in tools
            entered.set()
            await release.wait()
            return sse(call('policy_guidance', {'scenario': '核验 BR 实验'}))
        assert '专业规则' in str(outputs)
        if len(outputs) == 1:
            return sse(call('read', {'path': str(child / 'skills/video/SKILL.md')}))
        assert 'Read the cited snapshot.' in outputs[-1]
        return sse(reply('核验结论：配置已记录，线上状态待确认。'))

    async with local_model(serve) as url:
        path, child = make_bots(tmp_path, url, embedded=backend == 'memory')
        await check_live_delegation(path, tmp_path, backend, entered, release, requests)


async def check_live_delegation(path, tmp_path, backend, entered, release, requests):
    if backend == 'memory':
        store = MemoryStore()
    else:
        manifest = path / 'endpoints.yml'
        config = yaml.safe_load(manifest.read_text())
        config['base_store'] = {'type': 'sql', 'dialect': 'sqlite', 'db': 'trace.db'}
        manifest.write_text(yaml.safe_dump(config))
        store = SQLStore(db=str(path / 'trace.db'))
    store.enable_debug_log(tmp_path / 'debug.log')
    viewer = None
    try:
        bot = Agent.load_from_path(str(path), store=store)
        async with Application(bot) as app:
            submission = await app.submit(user_id='alice', session_id='parent', text='父对话私有信息')
            try:
                await asyncio.wait_for(entered.wait(), 8)
                start = next(e for e in await store.events('parent') if e['type'] == 'tool_started')
                child_reference = start['payload']['delegation']
                sid, rid = child_reference['session_id'], child_reference['run_id']
                inspector = await Inspector(bot, 'parent').for_delegation(start['event_id'])
                running = await inspector.info()
                assert running['session_id'] == sid and running['progress']['status'] == 'running'
                assert any(e['type'] == 'run_started' for e in (await inspector.events())['events'])
                viewer = DebugServer(Inspector(bot, 'parent'))
                debug_url = await viewer.start()
                query = {'delegation': start['event_id'], 'session_id': 'ignored-by-shell'}
                async with ClientSession() as client:
                    async with client.get(debug_url + 'api/info', params=query) as response:
                        assert response.status == 200
                        live_info = await response.json()
                        assert live_info['session_id'] == sid and live_info['bot'] == 'verify_video_experiment'
                        assert not live_info['multi_session']
                    async with client.get(debug_url + 'api/info', params={'delegation': 'invalid'}) as response:
                        assert response.status == 404
                with pytest.raises(ValueError, match='delegat'):
                    await app.history(sid)
                with pytest.raises(ValueError, match='delegat'):
                    await app.submit(user_id='alice', session_id=sid, text='inject')
            finally:
                release.set()
            receipt = await submission.wait()
            assert receipt['receipt']['status'] == 'completed'
            assert [row['text'] for row in receipt['messages']] == ['父对话私有信息', '主 Bot 最终回复']
            entries = await store.events(sid)
            assert next(e for e in entries if e['type'] == 'run_started')['run_id'] == rid
            assert entries[-1]['payload']['status'] == 'completed'
            assert child_reference['version'] == 'v1'
            assert entries[0]['payload']['metadata']['delegated_from']['tool_event_id'] == start['event_id']
            draft = await inspector.annotation()
            assert '核验 BR 实验' in draft and '配置已记录' in draft and '父对话私有信息' not in draft
            assert '专业规则' not in draft
            async with ClientSession() as client:
                async with client.get(debug_url + 'api/annotation', params=query) as response:
                    assert response.status == 200
                    assert response.headers['Content-Disposition'].endswith('"policy-draft.yml"')
                    assert await response.text() == draft
            debug = await inspector.model_debug()
            assert len(debug['records']) == 3
            assert [call['tool'] for call in (await store.trace(sid, rid))['calls']] == ['policy_guidance', 'read']
            parent_trace = await store.trace('parent', start['run_id'])
            assert parent_trace['calls'][0]['delegation'] == child_reference
            resources = bot.get_tool_registry().get('verify_video_experiment')._agent
            second = await app.submit(user_id='alice', session_id='parent', text='再核验一次')
            assert (await second.wait())['receipt']['status'] == 'completed'
            references = [e['payload']['delegation'] for e in await store.events('parent') if e['type'] == 'tool_started']
            assert len({ref['session_id'] for ref in references}) == 2
            assert len([r for r in requests if r['model'] == 'video-model']) == 6
            assert bot.get_tool_registry().get('verify_video_experiment')._agent is resources
        assert bot.get_tool_registry().get('verify_video_experiment')._agent is None
    finally:
        if viewer is not None:
            await viewer.close()
        if backend == 'sqlite':
            store.engine.dispose()
    if backend == 'sqlite':
        reopened = Agent.load_from_path(str(path))
        try:
            assert (await reopened.store.trace(sid, rid))['status'] == 'completed'
            historical = await Inspector(reopened).for_session('parent').for_delegation(start['event_id'])
            assert (await historical.info())['session_id'] == sid
            output = tmp_path / 'policy-draft.yml'
            await annotate(SimpleNamespace(operation='export', config=path, session=sid, output=output))
            assert yaml.safe_load(output.read_text()) == yaml.safe_load(draft)
        finally:
            await reopened.cleanup()
            reopened.store.engine.dispose()


async def test_concurrent_users_get_separate_delegated_sessions(tmp_path):
    both_entered, release = asyncio.Event(), asyncio.Event()
    tasks = set()

    async def serve(request):
        body = await request.json()
        messages = body['messages']
        text = next(m['content'] for m in messages if m['role'] == 'user')
        if body['model'] == 'parent-model':
            output = next((m['content'] for m in messages if m['role'] == 'tool'), None)
            if output:
                return sse(reply(json.loads(output)['reply']))
            return sse(call('verify_video_experiment', {'task': text}))
        tasks.add(text)
        if len(tasks) == 2:
            both_entered.set()
        await release.wait()
        return sse(reply('已核验 ' + text))

    async with local_model(serve) as url:
        path, _ = make_bots(tmp_path, url, version=None)
        store = MemoryStore()
        async with Application(Agent.load_from_path(str(path), store=store)) as app:
            submissions = [await app.submit(user_id=name, session_id=name, text=name + ' 的实验')
                           for name in ('alice', 'bob')]
            try:
                await asyncio.wait_for(both_entered.wait(), 8)
                ids = set()
                for name in ('alice', 'bob'):
                    start = next(e for e in await store.events(name) if e['type'] == 'tool_started')
                    assert 'version' not in start['payload']['delegation']
                    sid = start['payload']['delegation']['session_id']
                    ids.add(sid)
                    child = await store.events(sid)
                    assert child[0]['payload']['text'] == name + ' 的实验'
                assert len(ids) == 2
            finally:
                release.set()
            for name, submission in zip(('alice', 'bob'), submissions):
                result = await submission.wait()
                assert result['receipt']['status'] == 'completed'
                assert result['messages'][-1]['text'] == '已核验 ' + name + ' 的实验'


@pytest.mark.parametrize('case', ['missing', 'unrestricted', 'model-error', 'timeout', 'empty', 'cancelled'])
async def test_failed_delegation_ends_its_trace_and_parent_can_handle_errors(tmp_path, case):
    entered, released = asyncio.Event(), asyncio.Event()
    child_calls, tool_outcomes = [], []

    async def serve(request):
        body = await request.json()
        if body['model'] == 'parent-model':
            response = next((m for m in body['messages'] if m['role'] == 'tool'), None)
            if response is None:
                return sse(call('verify_video_experiment', {'task': '核验 BR 实验'}))
            tool_outcomes.append(json.loads(response['content'])['status'])
            return sse(reply('主 Bot 继续执行'))
        child_calls.append(body)
        entered.set()
        if case == 'model-error':
            return web.json_response({'error': {'message': 'fixture failed'}}, status=400)
        if case in ('timeout', 'cancelled'):
            await released.wait()
        return sse(reply(''))

    async with local_model(serve) as url:
        path, child = make_bots(tmp_path, url, timeout=2.5)
        store = MemoryStore()
        bot = Agent.load_from_path(str(path), store=store)
        if case == 'missing':
            (child / 'endpoints.yml').unlink()
        elif case == 'unrestricted':
            (child / 'agent.yml').write_text('environment: {type: machine}\n')
        processor = bot.create_processor()
        task = asyncio.create_task(processor.handle_message(Message(text='请求核验', session_id='parent',
                                                                    sender_id='alice', receiver='bot')))
        try:
            if case == 'cancelled':
                await asyncio.wait_for(entered.wait(), 8)
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
                assert not tool_outcomes
            else:
                assert await asyncio.wait_for(task, 12) == 'completed'
                assert tool_outcomes == ['timeout' if case == 'timeout' else 'failed']
            starts = [e for e in await store.events('parent') if e['type'] == 'tool_started']
            ref = starts[0]['payload']['delegation']
            trace = await store.trace(ref['session_id'], ref['run_id'])
            assert trace['status'] == ('interrupted' if case == 'cancelled' else 'failed')
            assert trace['delegation']['parent']['tool_event_id'] == starts[0]['event_id']
            assert len(child_calls) == (0 if case in ('missing', 'unrestricted') else 1)
            if case == 'empty':
                assert trace['error_type'] == 'MissingReply'
            assert not await store.unstarted_inputs(session_id=ref['session_id'])
        finally:
            released.set()
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await bot.cleanup()


async def test_child_checkpoint_failure_stops_parent_without_tool_result(tmp_path):
    class FailingStore(MemoryStore):
        async def save(self, dst):
            if dst.session_id.startswith('delegate:') and dst.execution.get('status') == 'running':
                raise OSError('child checkpoint unavailable')
            return await super().save(dst)

    models = []

    async def serve(request):
        body = await request.json()
        models.append(body['model'])
        if any(message['role'] == 'tool' for message in body['messages']):
            return sse(reply('Unexpected continuation'))
        return sse(call('verify_video_experiment', {'task': '核验 BR 实验'}))

    async with local_model(serve) as url:
        path, _ = make_bots(tmp_path, url)
        store = FailingStore()
        bot = Agent.load_from_path(str(path), store=store)
        try:
            with pytest.raises(OSError, match='child checkpoint unavailable'):
                await bot.create_processor().handle_message(
                    Message(text='请求核验', session_id='parent', sender_id='alice', receiver='bot'))
            events = await store.events('parent')
            assert not any(event['type'] == 'tool_result' for event in events)
            assert events[-1]['type'] == 'run_finished' and events[-1]['payload']['status'] == 'failed'
            assert models == ['parent-model']
        finally:
            await bot.cleanup()


@pytest.mark.parametrize('termination', ['cancel', 'timeout', 'cancel_after_timeout'])
async def test_termination_after_child_checkpoint_commits_closes_the_persisted_run(tmp_path, termination):
    committed = asyncio.Event()
    reconciling = asyncio.Event()
    pause_after = 'run_started' if termination == 'cancel' else 'bot_utter'

    class PausedStore(SQLStore):
        sid = None

        async def save(self, dst):
            await super().save(dst)
            if dst.session_id.startswith('delegate:') and dst.events[-1].type == pause_after:
                self.sid = dst.session_id
                committed.set()
                await asyncio.Future()

        async def load(self, session_id, agent=None):
            if termination == 'cancel_after_timeout' and session_id == self.sid and not reconciling.is_set():
                reconciling.set()
                await asyncio.Future()
            return await super().load(session_id, agent)

    async def serve(request):
        body = await request.json()
        if body['model'] == 'video-model':
            return sse(reply('核验结束'))
        result = next((m['content'] for m in body['messages'] if m['role'] == 'tool'), None)
        if result:
            assert json.loads(result)['status'] == 'timeout'
            return sse(reply('主 Bot 收到超时结果'))
        return sse(call('verify_video_experiment', {'task': '核验 BR 实验'}))

    async with local_model(serve) as url:
        path, _ = make_bots(tmp_path, url, timeout=2.5)
        store = PausedStore(db=str(tmp_path / 'trace.db'))
        bot = Agent.load_from_path(str(path), store=store)
        task = asyncio.create_task(bot.create_processor().handle_message(
            Message(text='请求核验', session_id='parent', sender_id='alice', receiver='bot')))
        try:
            await asyncio.wait_for(committed.wait(), 8)
            if termination == 'cancel_after_timeout':
                await asyncio.wait_for(reconciling.wait(), 8)
            if termination != 'timeout':
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert await asyncio.wait_for(task, 8) == 'completed'
            child = await store.load(store.sid)
            status, error = ('failed', 'TimeoutError') if termination == 'timeout' else ('interrupted', 'CancelledError')
            assert child.execution['status'] == status
            assert child.events[-1].type == 'run_finished'
            assert child.events[-1].payload['error_type'] == error
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await bot.cleanup()
            store.engine.dispose()


async def test_delegation_returns_committed_summary_when_child_reaches_limit(tmp_path):
    child_replies = 0
    results = []

    async def serve(request):
        nonlocal child_replies
        body = await request.json()
        if body['model'] == 'parent-model':
            tool_result = next((m['content'] for m in body['messages'] if m['role'] == 'tool'), None)
            if tool_result is None:
                return sse(call('verify_video_experiment', {'task': '核验 BR 实验'}))
            results.append(json.loads(tool_result))
            return sse(reply('主 Bot 收到摘要'))
        child_replies += 1
        if child_replies <= 8:
            return sse(call('policy_guidance', {'scenario': '核验 BR 实验'}, id=f'policy-{child_replies}'))
        assert body['tool_choice'] == 'none'
        return sse(reply('已核对配置，实时状态待确认。'))

    async with local_model(serve) as url:
        path, child = make_bots(tmp_path, url)
        manifest = child / 'agent.yml'
        config = yaml.safe_load(manifest.read_text())
        config['dialogue']['max_iterations'] = 10
        manifest.write_text(yaml.safe_dump(config))
        bot = Agent.load_from_path(str(path), store=MemoryStore())
        async with Application(bot) as app:
            submission = await app.submit(user_id='alice', session_id='parent', text='请求核验')
            assert (await submission.wait())['receipt']['status'] == 'completed'
        assert results == [{'status': 'limited', 'reply': '已核对配置，实时状态待确认。'}]


@pytest.mark.parametrize('content', ['path: ..\n', 'path: ../../absent\n', 'path: 3\n', 'timeout_seconds: 0\n'])
def test_delegate_discovery_rejects_invalid_references(tmp_path, content):
    path, _ = make_bots(tmp_path, 'http://127.0.0.1:1/v1')
    (path / 'bots/verify_video_experiment.yml').write_text(content)
    with pytest.raises(ValueError, match='verify_video_experiment'):
        Agent.load_from_path(str(path), store=MemoryStore())


def test_delegate_discovery_rejects_tool_name_collisions(tmp_path):
    path, _ = make_bots(tmp_path, 'http://127.0.0.1:1/v1')
    reference = path / 'bots/verify_video_experiment.yml'
    duplicate = reference.with_suffix('.yaml')
    duplicate.write_text(reference.read_text())
    with pytest.raises(ValueError, match='verify_video_experiment.*already'):
        Agent.load_from_path(str(path), store=MemoryStore())
    duplicate.unlink()
    reference.rename(reference.with_name('bash.yml'))
    with pytest.raises(ValueError, match='bash.*reserved'):
        Agent.load_from_path(str(path), store=MemoryStore())


def test_delegate_discovery_respects_tool_policy_and_loads_resources_lazily(tmp_path):
    path, child = make_bots(tmp_path, 'http://127.0.0.1:1/v1', embedded=True)
    manifest = path / 'agent.yml'
    config = yaml.safe_load(manifest.read_text())
    config['tools'] = {'deny': ['verify_video_experiment']}
    manifest.write_text(yaml.safe_dump(config))
    agent = Agent.load_from_path(str(path), store=MemoryStore())
    registry = agent.get_tool_registry()
    registry.validate()
    assert registry.get('verify_video_experiment').description == 'Verify a Video experiment'
    assert not registry.get_allowed_tools()
    assert not (child / 'workspace').exists()
