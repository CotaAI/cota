"""Pi's scheduler capability is bound to one authenticated incoming request."""
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from cota.agent import Agent
from cota.channels.events import InboundMessage
from cota.dst import DST
from cota.events import UserUtterEvent
from cota.executor.tools import FunctionTool, ToolPolicy, ToolRegistry
from cota.inputs import input_event_id
from cota.processor import Processor
from cota.runtime.pi_runtime import PiAgentRuntime
from cota.store import MemoryStore
from tests.test_pi_runtime import call


@pytest.mark.parametrize('policy, delegated, enabled', [
    ({}, False, False),
    ({'allow': ['group:all']}, False, False),
    ({'allow': ['group:all', 'schedule']}, False, True),
    ({'allow': ['schedule'], 'deny': ['schedule']}, False, False),
    ({'allow': ['schedule'], 'deny': ['group:all']}, False, False),
    ({'allow': ['schedule']}, True, False),
])
def test_only_an_explicit_top_level_opt_in_enables_scheduler(tmp_path, policy, delegated, enabled):
    (tmp_path / 'agent.yml').write_text(yaml.safe_dump({
        'tools': policy, 'deploy': 'service', 'environment': {'type': 'none'}}))
    (tmp_path / 'endpoints.yml').write_text('{}')
    agent = Agent.load_from_path(tmp_path, store=MemoryStore(), delegate_of='service' if delegated else None)
    assert getattr(agent, 'scheduler_enabled', None) is enabled
    agent.get_tool_registry().validate()


def test_application_tools_cannot_impersonate_the_schedule_tool():
    with pytest.raises(ValueError, match='schedule.*reserved'):
        ToolRegistry().register(FunctionTool('schedule', '', {}, lambda: 0))


def enable_scheduler(agent):
    agent.scheduler_enabled = True
    agent.get_tool_registry().set_policy(ToolPolicy(allow=['schedule']))
    agent.scheduler = Mock()
    agent.scheduler.manage = AsyncMock(return_value={'status': 'saved'})
    agent.scheduler.route = Mock(return_value={'channel': 'channel1', 'chat_id': 'room1', 'scope': 'account1'})


def model_request(agent, args):
    agent._llm_mock.generate_chat.side_effect = [
        {'tool_calls': [call('schedule', args)]}, {'content': 'done'},
    ]


def schemas(agent):
    return {s['function']['name']: s['function'] for s in
            agent._llm_mock.generate_chat.call_args_list[0].kwargs.get('tools', [])}


async def test_message_bus_invocation_binds_only_the_current_sender_and_route(mock_agent):
    enable_scheduler(mock_agent)
    args = {'action': 'create', 'name': 'meeting', 'text': 'prepare notes',
            'schedule': {'type': 'every', 'every_seconds': 3600}, 'notify': True}
    model_request(mock_agent, args)
    processor = Processor(mock_agent, MemoryStore())
    await processor.handle_inbound_message(InboundMessage(
        'channel1', 'alice', 'room1', 'schedule this', metadata={'thread_id': 't1'},
        session_key_override='conversation', message_id='request1'))

    schema = schemas(mock_agent)['schedule']['parameters']
    assert set(schema['properties']) == {'action', 'job_id', 'name', 'text', 'schedule', 'notify'}
    assert schema['additionalProperties'] is False
    assert schema['properties']['schedule']['additionalProperties'] is False
    assert set(schema['properties']['action']['enum']) == {
        'list', 'create', 'update', 'pause', 'resume', 'cancel', 'history'}
    mock_agent.scheduler.route.assert_called_once_with('channel1', 'room1', {'thread_id': 't1'})
    mock_agent.scheduler.manage.assert_awaited_once_with(
        'create', owner='alice', origin_session='conversation', route=mock_agent.scheduler.route.return_value,
        name='meeting', text='prepare notes', schedule={'type': 'every', 'every_seconds': 3600}, notify=True)
    assert next(e for e in processor.dst.events if e.type == 'tool_result').payload['status'] == 'success'


async def test_group_retry_uses_mentioned_input_even_after_another_speaker(mock_agent):
    enable_scheduler(mock_agent)
    mock_agent.dialogue['mode'] = 'group'
    model_request(mock_agent, {'action': 'list'})
    dst = DST('group-room', mock_agent)
    for name in ('alice', 'bob'):
        dst.append_event(UserUtterEvent(name, event_id=input_event_id(name), metadata={
            'sender': 'user', 'sender_id': name, 'mentioned': True, 'message_id': name, 'mode': 'group',
            'channel': 'channel1', 'chat_id': 'room1', 'channel_metadata': {'thread_id': name}}))
    runtime = PiAgentRuntime(mock_agent, dst, dst.session_id)
    runtime.group_trigger = {'mode': 'group', 'reason': 'mention', 'context_through': 2,
                             'input_event_id': input_event_id('alice'), 'context_input_id': input_event_id('bob')}
    await runtime.run()
    mock_agent.scheduler.manage.assert_awaited_once_with('list', owner='alice', origin_session='group-room',
                                                       route=mock_agent.scheduler.route.return_value)
    mock_agent.scheduler.route.assert_called_once_with('channel1', 'room1', {'thread_id': 'alice'})


@pytest.mark.parametrize('session, sender, mode, reason, mentioned, live, triggered', [
    ('schedule:run', 'alice', 'direct', None, False, True, True),
    ('delegate:run', 'alice', 'direct', None, False, True, True),
    ('s', '', 'direct', None, False, True, True),
    ('s', 'alice', 'direct', None, False, False, True),
    ('s', 'alice', 'group', 'proactive', False, True, True),
    ('s', 'alice', 'group', 'mention', False, True, True),
    ('s', 'alice', 'group', None, True, True, False),
    ('s', 'alice', 'direct', None, False, True, False),
])
async def test_ineligible_turn_does_not_offer_scheduler(mock_agent, session, sender, mode, reason, mentioned,
                                                        live, triggered):
    enable_scheduler(mock_agent)
    if not live:
        mock_agent.scheduler = None
    mock_agent.dialogue['mode'] = mode
    dst = DST(session, mock_agent)
    eid = input_event_id('request1')
    dst.append_event(UserUtterEvent('go', event_id=eid, metadata={
        'sender': 'user', 'sender_id': sender, 'message_id': 'request1', 'channel': 'application', 'chat_id': 'r',
        **({'mode': 'group', 'mentioned': mentioned} if mode == 'group' else {})}))
    runtime = PiAgentRuntime(mock_agent, dst, session)
    if triggered:
        runtime.group_trigger = {'input_event_id': eid, 'context_input_id': eid, 'context_through': 1,
                                 **({'mode': mode, 'reason': reason} if mode == 'group' else {})}
    await runtime.run()
    assert 'schedule' not in schemas(mock_agent)


@pytest.mark.parametrize('change', ['permission', 'scheduler'])
async def test_schedule_binding_is_checked_after_model_preparation(mock_agent, change):
    enable_scheduler(mock_agent)
    original = mock_agent.scheduler

    async def revoke(**kwargs):
        if mock_agent._llm_mock.generate_chat.await_count == 1:
            assert 'schedule' in {t['function']['name'] for t in kwargs['tools']}
            if change == 'permission':
                mock_agent.get_tool_registry().set_policy(ToolPolicy(allow=['group:all']))
            else:
                enable_scheduler(mock_agent)
            return {'tool_calls': [call('schedule', {'action': 'cancel', 'job_id': 'j'})]}
        return {'content': 'done'}

    mock_agent._llm_mock.generate_chat.side_effect = revoke
    processor = Processor(mock_agent, MemoryStore())
    await processor.handle_inbound_message(InboundMessage('application', 'alice', 'room', 'cancel'))
    original.manage.assert_not_called()
    mock_agent.scheduler.manage.assert_not_called()
    assert next(e for e in processor.dst.events if e.type == 'tool_result').payload['status'] == 'blocked'


async def test_history_includes_host_delivery_state_for_sdk_invocation(mock_agent):
    enable_scheduler(mock_agent)
    mock_agent.scheduler.route.return_value = None
    mock_agent.scheduler.manage.return_value = {'occurrences': [{'id': 'o', 'delivery': 'delivered'}]}
    model_request(mock_agent, {'action': 'history'})
    processor = Processor(mock_agent, MemoryStore())
    await processor.handle_inbound_message(InboundMessage('application', 'u', 's', 'show previous runs',
                                                          session_key_override='s'))
    mock_agent.scheduler.manage.assert_awaited_once_with('history', owner='u', origin_session='s', route=None)
    fact = next(e for e in processor.dst.events if e.type == 'tool_result')
    assert fact.payload['result']['occurrences'][0]['delivery'] == 'delivered'


async def test_group_metadata_is_preserved_but_cannot_override_the_schedule_target(mock_agent):
    from tests.integration.test_delivery_application import application

    mock_agent.dialogue['mode'] = 'group'
    mock_agent.cleanup = AsyncMock()
    mock_agent.scheduler_enabled = True
    app, configure = application(mock_agent, AsyncMock())
    await app.start(configure)
    try:
        inbound = InboundMessage('feishu', 'alice', 'r', 'remind me', mentioned=True,
                                 metadata={'thread_id': '123', 'chat_id': 'other-room', 'scope': 'other-account'})
        await (await app.submit_message(inbound)).wait()
        tracker = await app.store.load(inbound.session_key)
        metadata = tracker.latest_user_event.metadata
        assert metadata['channel_metadata'] == inbound.metadata
        route = mock_agent.scheduler.route(metadata['channel'], metadata['chat_id'], metadata['channel_metadata'])
        assert route == {'channel': 'feishu', 'scope': 'cli_test', 'chat_id': 'r', 'thread_id': '123'}
    finally:
        await app.close()


async def test_model_cannot_inject_scheduler_authority_or_precheck(mock_agent):
    enable_scheduler(mock_agent)
    base = {'action': 'create', 'name': 'test', 'text': 'hi', 'schedule': {'type': 'at', 'at': '+1h'}}
    mock_agent._llm_mock.generate_chat.side_effect = [{'tool_calls': [
        call('schedule', {**base, 'owner': 'other'}),
        call('schedule', {**base, 'route': {'chat_id': 'other'}}),
        call('schedule', {**base, 'pre_check': {'command': 'ignored'}}),
        call('schedule', {**base, 'schedule': {**base['schedule'], 'command': 'ignored'}}),
        call('schedule', {**base, 'schedule': {'type': 'every', 'every_seconds': 59}}),
    ]}, {'content': 'done'}]
    processor = Processor(mock_agent, MemoryStore())
    await processor.handle_inbound_message(InboundMessage('channel1', 'alice', 'room', 'go'))
    mock_agent.scheduler.manage.assert_not_called()
    results = [e.payload['status'] for e in processor.dst.events if e.type == 'tool_result']
    assert results == ['blocked'] * 5


async def test_invalid_routing_data_does_not_prevent_a_normal_reply(mock_agent):
    enable_scheduler(mock_agent)
    mock_agent.scheduler.route.side_effect = ValueError('invalid delivery target')
    processor = Processor(mock_agent, MemoryStore())
    await processor.handle_inbound_message(InboundMessage('channel1', 'alice', 'r', 'hello'))
    assert processor.dst.latest_bot_text() == 'hello'
    assert 'schedule' not in schemas(mock_agent)
