import pytest
from cota.agent import Agent
from cota.events import Event
from tests.resource_fixtures import skill_result
from cota.dst import DST
from cota.executor.tools.registry import ToolPolicy
from cota.runtime.pi_runtime import PiAgentRuntime


def test_agent_yml_tool_policy_is_loaded(tmp_path, monkeypatch):
    (tmp_path / 'agent.yml').write_text('system:\n  name: test\ntools:\n  deny: [web_fetch]\n')
    (tmp_path / 'endpoints.yml').write_text('{}')
    monkeypatch.setattr('cota.agent.create_user_memory', lambda _: None)
    agent = Agent.load_from_path(str(tmp_path))
    names = [t.name for t in agent.get_tool_registry().get_allowed_tools()]
    assert 'web_fetch' not in names


def test_empty_allow_list_does_not_grant_all_tools(mock_agent):
    policy = ToolPolicy(allow=[])
    assert not policy.is_allowed('web_fetch')
    assert not policy.is_allowed('lookup')


async def test_in_place_policy_changes_can_revoke_but_not_expand_a_turn(mock_agent):
    policy = ToolPolicy(deny=['web_fetch'])
    mock_agent.get_tool_registry().set_policy(policy)
    dst = DST('s', mock_agent)
    runtime = PiAgentRuntime(mock_agent, dst, 's')
    payload = {'extensionTools': [{'function': {'name': 'web_fetch'}}]}
    policy.deny.clear()
    assert (await runtime._requests.handle('prepare', payload))['tools'] == []
    fresh = PiAgentRuntime(mock_agent, dst, 's')
    assert (await fresh._requests.handle('prepare', payload))['tools'] == payload['extensionTools']
    policy.deny.add('web_fetch')
    assert (await fresh._requests.handle('prepare', payload))['tools'] == []


@pytest.mark.parametrize('key, names', [
    ('nativeTools', ['bash']),
    ('extensionTools', ['schedule']),
    ('extensionTools', ['web_fetch', 'web_fetch']),
])
async def test_rejects_worker_schemas_outside_bound_tools(mock_agent, key, names):
    runtime = PiAgentRuntime(mock_agent, DST('s', mock_agent), 's')
    payload = {key: [{'function': {'name': name}} for name in names]}
    with pytest.raises(ValueError, match='Pi .*tool'):
        await runtime._requests.handle('prepare', payload)


def test_bot_tool_policy_is_independent_of_skill_trace(mock_agent):
    mock_agent._tool_registry.set_policy(ToolPolicy(deny=['web_fetch']))
    dst = DST('s', mock_agent)
    rt = PiAgentRuntime(agent=mock_agent, dst=dst, session_id='s')
    extensions = [{'function': {'name': 'web_fetch'}}]
    schemas = rt._tools.schemas(extension_tools=extensions)
    assert 'web_fetch' not in [s['function']['name'] for s in schemas]
    for label in ('SearchWeb', 'unknown'):
        dst.append_event(Event('run_started', {}, run_id=f'read-{label}'))
        dst.append_event(skill_result(label))
        assert rt._tools.schemas(extension_tools=extensions) == schemas
        dst.append_event(Event('run_finished', {'status': 'completed'}))
        assert rt._tools.schemas(extension_tools=extensions) == schemas



def test_setup_command_uses_lockfile_and_disables_install_scripts(monkeypatch):
    from types import SimpleNamespace
    from cota.runtime.pi_setup import setup
    calls = []
    monkeypatch.setattr('shutil.which', lambda name: '/bin/' + name)
    def run(args, **kwargs):
        calls.append((args, kwargs))
        return SimpleNamespace(stdout='v22.19.0\n')
    monkeypatch.setattr('subprocess.run', run)
    setup()
    install = next(args for args, _ in calls if 'ci' in args)
    assert '--ignore-scripts' in install
    assert '--prefix' in install
    assert all(not kwargs.get('shell') for _, kwargs in calls)


def test_setup_rejects_old_node(monkeypatch):
    from types import SimpleNamespace
    from cota.runtime.pi_setup import setup
    monkeypatch.setattr('shutil.which', lambda name: '/bin/' + name)
    monkeypatch.setattr('subprocess.run', lambda *a, **kw: SimpleNamespace(stdout='v20.0.0\n'))
    with pytest.raises(RuntimeError, match='22.19.0'):
        setup(check_only=True)


@pytest.mark.parametrize('field', ['max_images', 'max_image_bytes', 'max_tokens'])
@pytest.mark.parametrize('value', [0, -1, True, '8', 1.5])
def test_image_budget_settings_are_positive_integers(field, value):
    from cota.config import validate_bot_config
    with pytest.raises(ValueError, match=field):
        validate_bot_config({'dialogue': {'compaction': {field: value}}})


def test_image_budget_settings_are_part_of_the_bot_contract():
    from cota.config import validate_bot_config
    validate_bot_config({'dialogue': {'compaction': {'max_images': 8, 'max_image_bytes': 16777216}}})


def test_working_context_budget_is_configurable():
    from cota.config import validate_bot_config
    validate_bot_config({'dialogue': {'compaction': {'trigger_tokens': 64000, 'keep_recent_tokens': 12000,
                                                  'max_tokens': 8192}}})


def test_summary_output_cannot_exceed_an_explicit_reserve():
    from cota.config import validate_bot_config
    with pytest.raises(ValueError, match='reserve_tokens'):
        validate_bot_config({'dialogue': {'compaction': {'max_tokens': 8000, 'reserve_tokens': 4000}}})


@pytest.mark.parametrize('value', [0, 1, -1, True, '64000', 1.5])
def test_invalid_working_context_budget_fails_before_resources(value):
    from cota.config import validate_bot_config
    with pytest.raises(ValueError, match='trigger_tokens'):
        validate_bot_config({'dialogue': {'compaction': {'trigger_tokens': value}}})


def test_knowledge_binding_revoked_on_source_change(mock_agent, tmp_path):
    from cota.knowledge import KnowledgeSource
    mock_agent.knowledge = KnowledgeSource('old', 'old', 'old', tmp_path, ())
    turn = PiAgentRuntime(mock_agent, DST('s', mock_agent), 's')._tools
    assert turn.extension_allowed('query_knowledge')
    mock_agent.knowledge = KnowledgeSource('new', 'new', 'new', tmp_path, ())
    assert not turn.extension_allowed('query_knowledge')
    assert 'knowledge' not in turn.worker_options()
    fresh = PiAgentRuntime(mock_agent, DST('s', mock_agent), 's')._tools
    assert fresh.worker_options()['knowledge'] == {'guidance': 'new'}


def test_image_binding_cannot_change_mid_turn(mock_agent):
    endpoint = {'key': 'old', 'apibase': 'https://example.invalid', 'model': 'img'}
    mock_agent._image_endpoints = {'image-generate': endpoint}
    turn = PiAgentRuntime(mock_agent, DST('s', mock_agent), 's')._tools
    assert turn.authorize_pi('image_generate')
    endpoint['key'] = 'new'
    assert not turn.authorize_pi('image_generate')
    assert 'imageGenerate' not in turn.worker_options()
    fresh = PiAgentRuntime(mock_agent, DST('s', mock_agent), 's')._tools
    assert fresh.worker_options()['imageGenerate']['apiKey'] == 'new'


def test_turn_rejects_a_different_registry_with_the_same_tool_name(mock_agent):
    from cota.executor.tools import FunctionTool, ToolRegistry
    old = mock_agent.get_tool_registry()
    old.register(FunctionTool('report', 'old', {}, lambda: {}))
    turn = PiAgentRuntime(mock_agent, DST('s', mock_agent), 's')._tools
    assert turn.resolve('report').description == 'old'
    mock_agent._tool_registry = ToolRegistry()
    mock_agent._tool_registry.register(FunctionTool('report', 'new', {}, lambda: {}))
    assert turn.resolve('report') is None
    assert turn.schemas() == []
