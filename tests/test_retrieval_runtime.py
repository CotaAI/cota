"""Knowledge delegation and Policy lookup through Pi, Store and replay."""
import asyncio
import json
from threading import Event as ThreadEvent
from unittest.mock import AsyncMock

from aiohttp import web
import pytest
import yaml

from cota.agent import Agent
from cota.dst import DST
from cota.events import Event, UserUtterEvent
from cota.runtime.pi_runtime import PiAgentRuntime
from cota.store import MemoryStore, SQLStore


def tool_calls(*calls):
    return {'role': 'assistant', 'tool_calls': [
        {'index': index, 'id': name, 'type': 'function',
         'function': {'name': name, 'arguments': json.dumps(args)}}
        for index, (name, args) in enumerate(calls)]}


@pytest.mark.parametrize('backend', ['memory', 'sqlite'])
@pytest.mark.parametrize('debug', [False, True])
async def test_pi_knowledge_delegates_with_isolated_context_and_live_files(tmp_path, backend, debug):
    vault = tmp_path / 'vault'
    wiki = vault / 'wiki'
    wiki.mkdir(parents=True)
    (wiki / 'overview.md').write_text('PRIVATE_INTERMEDIATE\n[[wiki/refund|细则]]', encoding='utf-8')
    detail = wiki / 'refund.md'
    detail.write_text('退款期限是七天。', encoding='utf-8')
    bot = tmp_path / 'bot'
    knowledge = bot / 'knowledge'
    knowledge.mkdir(parents=True)
    (knowledge / 'KNOWLEDGE.md').write_text(
        '---\nname: support\ndescription: Refund documents\nroot: ../vault\ninclude: [wiki]\n---\n'
        'Start at wiki/overview.md.', encoding='utf-8')
    policy = bot / 'policy'
    policy.mkdir()
    (policy / 'POLICY.md').write_text(
        '---\nname: support\ndescription: refunds\n---\n'
        '## refund-query\n- User: 退款\n- Bot:\n  - Reply: 请提供订单号。\n', encoding='utf-8')

    parent, child = [], []

    async def serve(request):
        body = await request.json()
        messages = body['messages']
        names = {item['function']['name'] for item in body.get('tools', [])}
        outputs = [item['content'] for item in messages if item['role'] == 'tool']
        if 'read_note' in names:
            child.append(body)
            assert names == {'read_note', 'search_notes'}
            assert 'PRIVATE_PARENT_MESSAGE' not in str(messages)
            if not outputs:
                delta = tool_calls(('read_note', {'path': 'wiki/overview.md'}))
            elif len(outputs) == 1:
                assert '[[wiki/refund|细则]]' in str(outputs)
                delta = tool_calls(('read_note', {'path': 'wiki/refund.md'}))
            else:
                days = '七天' if '七天' in str(outputs[-1]) else '十天'
                delta = {'role': 'assistant', 'content': f'退款期限是{days}。来源：wiki/refund.md。'}
        else:
            parent.append(body)
            assert 'query_knowledge' in names
            assert 'search_knowledge' not in names
            assert 'PRIVATE_INTERMEDIATE' not in str(messages)
            assert 'read_note' not in str(messages)
            if len(parent) in (1, 3):
                assert 'Refund documents' in messages[0]['content']
                description = next(item['function']['description'] for item in body['tools']
                                   if item['function']['name'] == 'query_knowledge')
                assert 'Refund documents' not in description
                delta = tool_calls(('query_knowledge', {'query': '退款期限是多久？'}),
                                   ('policy_guidance', {'scenario': '退款'}))
            else:
                expected = '七天' if len(parent) == 2 else '十天'
                assert expected in str(outputs)
                delta = {'role': 'assistant', 'content': f'退款：{expected}。'}
        finish = 'tool_calls' if 'tool_calls' in delta else 'stop'
        frames = [{'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]},
                  {'choices': [{'index': 0, 'delta': {}, 'finish_reason': finish}]}]
        return web.Response(text=''.join('data: ' + json.dumps(frame) + '\n\n' for frame in frames)
                            + 'data: [DONE]\n\n', content_type='text/event-stream')

    app = web.Application()
    app.router.add_post('/v1/chat/completions', serve)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, '127.0.0.1', 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    (bot / 'agent.yml').write_text('deploy: service\nenvironment: {type: none}\n', encoding='utf-8')
    (bot / 'endpoints.yml').write_text(yaml.safe_dump({'llms': {'default': {
        'key': 'local-only', 'model': 'test', 'apibase': f'http://127.0.0.1:{port}/v1',
        'context_window': 100000}}}), encoding='utf-8')
    store = MemoryStore() if backend == 'memory' else SQLStore(db=str(tmp_path / 'sessions.db'))
    if debug:
        store.enable_debug_log(tmp_path / 'debug.log')
    agent = None
    try:
        agent = Agent.load_from_path(str(bot), store=store)
        await agent.async_setup()
        dst = DST('retrieval', agent)
        dst.append_event(UserUtterEvent('PRIVATE_PARENT_MESSAGE'))
        await PiAgentRuntime(agent, dst, dst.session_id, max_iterations=5,
                             checkpoint=store.save, store=store).run()
        assert dst.execution['status'] == 'completed'
        starts = [event for event in dst.events if event.type == 'tool_started']
        assert [event.tool for event in starts] == ['query_knowledge', 'policy_guidance']
        assert starts[1].payload['llm_event_id'] == starts[0].event_id
        results = [event for event in dst.events if event.type == 'tool_result']
        assert len(results) == 2
        assert '七天' in str(results[0].result)
        assert results[1].payload['result']['details']['hits'] == 1
        assert '1条结果' in results[1].payload['context']['summary']
        assert 'PRIVATE_INTERMEDIATE' not in str(results[0].result)
        if debug:
            trace = results[0].payload['debug']['subagent']
            assert trace['parent_tool_event_id'] == starts[0].event_id
            assert [step['arguments']['path'] for step in trace['tools']] == [
                'wiki/overview.md', 'wiki/refund.md']
            assert 'PRIVATE_INTERMEDIATE' in str(trace)
            headers = await store.model_debug_headers(dst.session_id)
            requests = [await store.model_debug(dst.session_id, row['request_id'])
                        for row in headers if row['purpose'] == 'subagent']
            assert len(requests) == 3
            assert {req['parent_tool_event_id'] for req in requests} == {starts[0].event_id}
        else:
            assert 'debug' not in results[0].payload
            assert await store.model_debug_headers(dst.session_id) == []

        detail.write_text('退款期限是十天。', encoding='utf-8')
        restored = await store.load(dst.session_id, agent)
        assert restored.state_dict() == DST.from_events(dst.session_id, dst.events, agent).state_dict()
        restored.append_event(UserUtterEvent('再核对一次'))
        await PiAgentRuntime(agent, restored, restored.session_id, max_iterations=5,
                             checkpoint=store.save, store=store).run()
        assert restored.execution['status'] == 'completed'
        assert len(parent) == 4 and len(child) == 6
        assert '十天' in str(parent[-1]['messages'])
        assert '七天' not in str(child[3]['messages'])
    finally:
        if agent is not None:
            await agent.cleanup()
        await runner.cleanup()
        if backend == 'sqlite':
            store.engine.dispose()


async def test_delegated_model_failure_is_a_tool_result(tmp_path, mock_agent):
    from cota.knowledge import KnowledgeSource

    folder = tmp_path / 'knowledge'
    folder.mkdir()
    (folder / 'KNOWLEDGE.md').write_text('---\nname: support\ndescription: Refund notes\n---\n', encoding='utf-8')
    mock_agent.knowledge = KnowledgeSource.load(tmp_path)
    store = MemoryStore()
    store.enable_debug_log(tmp_path / 'debug.log')
    parent, child = [], []

    async def model(**request):
        names = {item['function']['name'] for item in request.get('tools', [])}
        if 'read_note' in names:
            child.append(request)
            assert 'private parent input' not in str(request['messages'])
            raise RuntimeError('local provider failure')
        parent.append(request)
        if len(parent) == 1:
            return {'tool_calls': [{'id': 'query', 'function': {'name': 'query_knowledge',
                                   'arguments': '{"query":"refund deadline"}'}}]}
        assert 'could not produce a complete answer' in str(request['messages'])
        return {'content': '暂时无法核实。'}

    mock_agent._llm_mock.generate_chat.side_effect = model
    dst = DST('failure', mock_agent)
    dst.append_event(UserUtterEvent('private parent input'))
    await PiAgentRuntime(mock_agent, dst, dst.session_id, max_iterations=4,
                         checkpoint=store.save, store=store).run()
    assert dst.execution['status'] == 'completed'
    assert (len(child), len(parent)) == (1, 2), [(e.type, e.payload) for e in dst.events]
    tool = next(event for event in dst.events if event.type == 'tool_result')
    assert tool.payload['status'] == 'error'
    assert dst.latest_bot_text() == '暂时无法核实。'


def active_knowledge_call(agent, *, store=None, checkpoint=None):
    dst = DST('cancel', agent)
    dst.append_event(UserUtterEvent('lookup'))
    dst.append_event(Event('run_started', {'input_event_id': dst.latest_user_event.event_id}, run_id='run'))
    args = {'query': 'refund'}
    start = Event('tool_started', {'tool_call_id': 'knowledge',
                                   'tool': 'query_knowledge', 'arguments': args}, run_id='run')
    dst.append_event(start)
    return PiAgentRuntime(agent, dst, dst.session_id, store=store, checkpoint=checkpoint), start, args


async def test_knowledge_read_releases_bridge_at_child_deadline(mock_agent):
    entered, release, stopped = ThreadEvent(), ThreadEvent(), ThreadEvent()
    observed_cancel = []

    class SlowSource:
        def execute(self, name, args, *, cancelled=None):
            entered.set()
            release.wait(.8)
            observed_cancel.append(cancelled is not None and cancelled.is_set())
            stopped.set()
            return {'content': [{'type': 'text', 'text': 'late data'}], 'details': {}, 'isError': False}

    mock_agent.knowledge = SlowSource()
    runtime, _, _ = active_knowledge_call(mock_agent)
    try:
        result = await asyncio.wait_for(runtime._requests.handle('subagent_tool', {
            'toolCallId': 'knowledge', 'name': 'read_note', 'args': {'path': 'note.md'}, 'timeoutMs': 100,
        }), .5)
        assert entered.is_set() and not stopped.is_set()
        assert result['isError'] and result['details']['status'] == 'timeout'
    finally:
        release.set()
        await asyncio.to_thread(stopped.wait, 1)
    assert observed_cancel == [True]


async def test_abandoned_child_model_start_is_released_before_parent_resumes(mock_agent, tmp_path):
    mock_agent.knowledge = object()
    store = MemoryStore()
    store.enable_debug_log(tmp_path / 'debug.log')
    checkpoint = AsyncMock()
    runtime, start, args = active_knowledge_call(mock_agent, store=store, checkpoint=checkpoint)
    child = await runtime._requests.handle('model_begin', {'purpose': 'subagent', 'model': 'child',
                                                          'toolCallId': 'knowledge'})
    checkpoint.assert_not_awaited()  # The parent tool's start is already committed.
    await runtime._requests.handle('tool_result', {'toolCallId': 'knowledge', 'name': 'query_knowledge',
        'args': args, 'result': {'content': [{'type': 'text', 'text': 'Knowledge query timed out.'}],
                                 'details': {'status': 'timeout'}, 'isError': True}})
    diagnostic = await store.model_debug('cancel', child['request_id'])
    assert diagnostic['status'] == 'interrupted'
    assert diagnostic['parent_tool_event_id'] == start.event_id
    assert not runtime._requests.models.active
    await runtime._requests.handle('model_begin', {'purpose': 'dialogue', 'model': 'parent'})
