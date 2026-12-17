"""Exercise the runtime through the same request callback passed to the Pi worker."""
import asyncio
from unittest.mock import AsyncMock

import pytest

from cota.dst import DST
from cota.events import UserUtterEvent
from cota.runtime.pi_bridge import PiExecutionError
from cota.runtime.pi_runtime import PiAgentRuntime
from cota.store import MemoryStore


def turn(agent, checkpoint):
    dst = DST('test', agent)
    dst.append_event(UserUtterEvent('first'))
    return PiAgentRuntime(agent, dst, dst.session_id, checkpoint=checkpoint,
                          prompt='Question: {{latest_user_query}}')


async def test_start_is_committed_before_worker_and_duplicate_input_is_ignored(mock_agent):
    commits = []

    async def save(dst):
        commits.append(dst.events[-1].type)

    runtime = turn(mock_agent, save)

    async def worker(options, request):
        assert commits == ['run_started']
        assert options['messages'][-1]['role'] == 'user'
        payload = {'skillPrompt': 'skills', 'toolPrompt': 'tools'}
        native = await request('prepare', {**payload, 'native': True})
        adapter = await request('prepare', payload)
        assert native.pop('systemPrompt').endswith('skillstools')
        assert native == adapter
        assert 'first' in native['runtimeContext']
        assert 'first' not in native['messages'][0]['content']
        return {'status': 'completed'}

    runtime._bridge.run = AsyncMock(side_effect=worker)
    await runtime.run()
    await runtime.run()
    runtime._bridge.run.assert_awaited_once()
    assert commits == ['run_started', 'run_started', 'run_started', 'run_finished']
    assert [e.type for e in runtime.dst.events] == ['user_utter', 'run_started', 'run_finished']


@pytest.mark.parametrize('reason', ['cancelled', 'failed', 'protocol'])
async def test_interruption_ends_preview_and_records_terminal_status(mock_agent, reason):
    store = MemoryStore()
    runtime = turn(mock_agent, store.save)
    preview = AsyncMock()
    runtime.set_stream_callback(preview)
    error = PiExecutionError('worker stopped', code=reason, phase='tool')
    request_id = None

    async def worker(options, request):
        nonlocal request_id
        response = await request('model_begin', {'purpose': 'dialogue', 'model': 'test'})
        request_id = response['request_id']
        if reason == 'protocol':
            await request('unknown', {})
        raise error

    runtime._bridge.run = worker
    with pytest.raises(ValueError if reason == 'protocol' else PiExecutionError) as exc:
        await runtime.run()
    saved = await store.load('test')
    assert saved.execution['status'] == ('interrupted' if reason == 'cancelled' else 'failed')
    assert [event.type for event in saved.events] == ['user_utter', 'run_started', 'run_finished']
    if reason == 'protocol':
        assert 'Unknown Pi request' in str(exc.value)
    else:
        assert exc.value is error
        assert saved.events[-1].payload['code'] == reason
        assert saved.events[-1].payload['phase'] == 'tool'
    preview.assert_awaited_once_with({'session_id': 'test', 'run_id': saved.execution['run_id'],
                                     'phase': 'error', 'request_id': request_id})


async def test_cancelled_start_checkpoint_prevents_worker_and_is_never_retried(mock_agent):
    save = AsyncMock(side_effect=asyncio.CancelledError())
    runtime = turn(mock_agent, save)
    runtime._bridge.run = AsyncMock()
    with pytest.raises(asyncio.CancelledError):
        await runtime.run()
    assert runtime.checkpoint_failed and runtime.checkpoint_cancelled
    assert runtime.dst.execution['status'] == 'interrupted'
    with pytest.raises(RuntimeError, match='checkpoint failed'):
        await runtime.checkpoint()
    save.assert_awaited_once()
    runtime._bridge.run.assert_not_awaited()


@pytest.mark.parametrize('group', [False, True])
async def test_context_uses_bound_input_even_when_newer_messages_are_visible(mock_agent, group):
    if group:
        mock_agent.dialogue['mode'] = 'group'
    runtime = turn(mock_agent, AsyncMock())
    dst = runtime.dst
    first = dst.latest_user_event
    dst.append_event(UserUtterEvent('newer'))
    runtime.group_trigger = {
        'input_event_id': first.event_id, 'context_input_id': dst.latest_user_event.event_id,
        'context_through': 2, **({'mode': 'group', 'reason': 'mention'} if group else {}),
    }

    async def worker(options, request):
        projection = await request('prepare', {'native': True})
        assert '"latest_user_query": "first"' in projection['runtimeContext']
        assert 'newer' not in projection['runtimeContext']
        assert ('Group trigger:' in projection['runtimeContext']) == group
        assert ('Group conversation:' in projection['systemPrompt']) == group
        return {'status': 'completed'}

    runtime._bridge.run = worker
    await runtime.run()
