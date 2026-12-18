"""Offline Bot validation, resource ownership and execution-time configuration."""
import asyncio
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml

from cota.agent import Agent
from cota.bot_check import check_bot
from cota.store import SQLStore


CHAT = {'model': 'example', 'apibase': 'https://example.invalid/v1', 'key': 'local-test'}
SQL = {'type': 'sql', 'dialect': 'sqlite', 'db': 'data/state.db'}


def write_bot(root, config=None, endpoints=None):
    root.mkdir(exist_ok=True)
    (root / 'agent.yml').write_text(yaml.safe_dump(config or {}))
    (root / 'endpoints.yml').write_text(yaml.safe_dump(
        endpoints if endpoints is not None else {'llms': {'default': CHAT}, 'base_store': SQL}))


@pytest.mark.parametrize('filename,content', [
    ('agent.yml', 'deploy: service\ndeploy: personal'),
    ('endpoints.yml', 'llms: {a: {key: secret-value, key: other}}'),
    ('endpoints.yml', 'secret-value: 1\nsecret-value: 2'),
    ('endpoints.yml', 'llms: [secret-value'),
])
async def test_ambiguous_or_broken_yaml_is_rejected_without_echoing_values(tmp_path, filename, content):
    write_bot(tmp_path)
    (tmp_path / filename).write_text(content)
    with pytest.raises(ValueError, match=filename) as offline:
        await check_bot(tmp_path)
    with pytest.raises(ValueError, match=filename) as live:
        Agent.load_from_path(tmp_path)
    assert 'secret-value' not in str(offline.value) + str(live.value)
    assert not (tmp_path / 'workspace').exists()


@pytest.mark.parametrize('settings,override,error', [
    ({'dialogue': {'llm': 'missing'}}, {}, 'dialogue.llm'),
    ({'dialogue': {'llm': 'image-generate'}}, {'llms': {'image-generate': CHAT}}, 'dialogue.llm'),
    ({}, {'llms': {'default': {**CHAT, 'vision': 'false'}}}, 'vision'),
    ({}, {'llms': {'default': {**CHAT, 'context_window': True}}}, 'context_window'),
    ({}, {'llms': {'default': {**CHAT, 'type': 'bad-client'}}}, 'type'),
    ({}, {'llms': {'default': {**CHAT, 'reasoning_effort': 'invalid'}}}, 'reasoning_effort'),
    ({}, {'base_store': {'snapshot_interval': 0}}, 'snapshot_interval'),
    ({}, {'embeddings': []}, 'embeddings'),
    ({}, {'channels': {'web': True}}, 'channels'),
])
async def test_invalid_definitions_fail_before_opening_resources(tmp_path, settings, override, error):
    write_bot(tmp_path, settings, {'llms': {'default': CHAT}, 'base_store': SQL, **override})
    with patch('cota.agent.Store.create', side_effect=AssertionError('created store')), \
            patch('cota.agent.LLM', side_effect=AssertionError('created client')):
        with pytest.raises(ValueError, match=error):
            await check_bot(tmp_path)
        with pytest.raises(ValueError, match=error):
            Agent.load_from_path(tmp_path)
    assert not (tmp_path / 'data').exists()
    assert not (tmp_path / 'workspace').exists()


def test_merge_does_not_share_nested_input_or_defaults():
    original = {'tools': {'deny': ['web_fetch']}, 'dialogue': {'compaction': {'max_images': 3}}}
    merged = Agent.merge_agent_config(original)
    merged['tools']['deny'].clear()
    merged['dialogue']['compaction']['max_images'] = 1
    merged['system']['description'] = 'edited'
    assert original['tools']['deny'] == ['web_fetch']
    assert original['dialogue']['compaction']['max_images'] == 3
    assert Agent.merge_agent_config({})['system']['description'] != 'edited'


async def test_empty_sdk_configuration_and_placeholder_authoring(tmp_path):
    write_bot(tmp_path, endpoints={})
    agent = Agent.load_from_path(tmp_path)
    with pytest.raises(ValueError, match='llms'):
        agent.llm_instance()
    await agent.cleanup()
    write_bot(tmp_path, endpoints={'llms': {'default': {'model': '', 'key': '', 'apibase': ''}}})
    assert any('待填写' in warning for warning in await check_bot(tmp_path))
    with pytest.raises(ValueError, match='endpoints.yml'):
        Agent.load_from_path(tmp_path)


async def test_loading_is_bound_to_bot_directory_and_only_owns_local_engines(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    root = tmp_path / 'bot'
    write_bot(root, endpoints={'base_store': SQL})
    external = SQLStore(db=':memory:')
    try:
        agent = Agent.load_from_path('bot', store=external)
        monkeypatch.chdir(root)
        assert agent.config_path == str(root)
        assert agent.files.root == root / '.cota/files'
        with patch.object(external.engine, 'dispose') as borrowed, \
                patch.object(agent.user_memory._engine, 'dispose') as owned:
            await asyncio.gather(agent.cleanup(), agent.cleanup())
            borrowed.assert_not_called()
            owned.assert_called_once()
        agent.user_memory._engine.dispose()
    finally:
        external.engine.dispose()


async def test_setup_is_serialized_and_can_retry_a_failed_initialization():
    agent = Agent()
    agent.init_embeddings = AsyncMock(side_effect=[ValueError('bad index'), None])
    with pytest.raises(ValueError, match='bad index'):
        await agent.async_setup()
    async def pause():
        await asyncio.sleep(0)
    agent.init_embeddings.side_effect = pause
    await asyncio.gather(agent.async_setup(), agent.async_setup())
    assert agent.init_embeddings.await_count == 2
    await agent.cleanup()


async def test_cleanup_releases_owned_stores_even_if_a_client_fails(tmp_path):
    write_bot(tmp_path, endpoints={'base_store': SQL})
    agent = Agent.load_from_path(tmp_path)
    client = Mock(close=AsyncMock(side_effect=RuntimeError('close error')))
    agent.llms = {'first': client, 'alias': client}
    with patch.object(agent.store.engine, 'dispose', wraps=agent.store.engine.dispose) as store, \
            patch.object(agent.user_memory._engine, 'dispose', wraps=agent.user_memory._engine.dispose) as memory:
        with pytest.raises(RuntimeError, match='close error'):
            await agent.cleanup()
        store.assert_called_once()
        memory.assert_called_once()
        client.close.assert_awaited_once()


def test_rollback_only_closes_owned_store_when_memory_fails(tmp_path):
    write_bot(tmp_path, endpoints={'base_store': SQL})
    external = SQLStore(db=':memory:')
    try:
        with patch('cota.agent.create_user_memory', side_effect=OSError('memory failed')), \
                patch.object(SQLStore, 'close', autospec=True, side_effect=SQLStore.close) as close:
            with pytest.raises(OSError, match='memory failed'):
                Agent.load_from_path(tmp_path)
            with pytest.raises(OSError, match='memory failed'):
                Agent.load_from_path(tmp_path, store=external)
            close.assert_called_once()
            assert close.call_args.args[0] is not external
    finally:
        external.close()


async def test_delegate_never_opens_own_database_or_closes_parent(tmp_path):
    write_bot(tmp_path, endpoints={'base_store': SQL})
    parent = SQLStore(db=':memory:')
    try:
        with patch.object(parent, 'close') as close:
            child = Agent.load_from_path(tmp_path, store=parent, delegate_of='personal')
            assert child.store is parent and child.user_memory is None
            assert not (tmp_path / 'data').exists()
            await child.cleanup()
            close.assert_not_called()
    finally:
        parent.close()


async def test_sql_defaults_and_connection_options_are_consistent(tmp_path):
    from cota.endpoints import store_config
    defaults = store_config(tmp_path, {'base_store': {'type': 'sql'}})
    assert defaults['dialect'] == 'mysql+pymysql' and defaults['db'] == 'mysql'
    settings = {**SQL, 'dialect': 'sqlite+pysqlite', 'db': 'data/a?b.db', 'query': {'timeout': '2'}}
    write_bot(tmp_path, endpoints={'base_store': settings})
    agent = Agent.load_from_path(tmp_path)
    try:
        assert agent.store.engine.url == agent.user_memory._engine.url
        assert (tmp_path / settings['db']).is_file()
        assert agent.store.engine.url.query['timeout'] == '2'
    finally:
        await agent.cleanup()


async def test_file_agent_initializes_only_selected_clients(tmp_path):
    write_bot(tmp_path, endpoints={
        'llms': {'default': CHAT, 'evaluator': CHAT, 'image-generate': CHAT},
        'embeddings': {'semantic': CHAT},
    })
    client = Mock(close=AsyncMock())
    with patch('cota.llm.llm.LLMClientFactory.create_client', return_value=client) as create, \
            patch('openai.AsyncOpenAI') as embedding:
        agent = Agent.load_from_path(tmp_path)
        assert 'processor' not in vars(agent)
        create.assert_not_called()
        assert agent.llm_instance().client is client
        assert agent.llm_instance('default').client is client
        await agent.cleanup()
        with pytest.raises(RuntimeError, match='closed'):
            agent.llm_instance('evaluator').client
        with pytest.raises(RuntimeError, match='closed'):
            await agent.embedding_client().embed(['query'])
        create.assert_called_once_with(CHAT)
        client.close.assert_awaited_once()
        embedding.assert_not_called()


def test_server_factory_failure_releases_agent(tmp_path):
    from types import SimpleNamespace
    from cota.cli.run import run
    args = SimpleNamespace(config=str(tmp_path), debug=False, host='localhost', port=5005, ssl_cert=None, ssl_key=None)
    agent = Mock(cleanup=AsyncMock())
    with patch.object(Agent, 'load_from_path', return_value=agent), \
            patch('cota.server.create_app', side_effect=ValueError('invalid channel')), \
            pytest.raises(ValueError, match='invalid channel'):
        run(args)
    agent.cleanup.assert_awaited_once()


async def test_explicit_knowledge_tool_needs_source_unless_denied(tmp_path):
    write_bot(tmp_path, {'tools': {'allow': ['query_knowledge']}})
    warnings = await check_bot(tmp_path)
    assert len(warnings) == 1 and 'knowledge/KNOWLEDGE.md' in warnings[0]
    write_bot(tmp_path, {'tools': {'allow': ['query_knowledge'], 'deny': ['query_knowledge']}})
    assert not await check_bot(tmp_path)
    write_bot(tmp_path, {'tools': {'allow': ['query_knowledge']}})
    (tmp_path / 'knowledge').mkdir()
    (tmp_path / 'knowledge/KNOWLEDGE.md').write_text('---\nname: notes\ndescription: Reference notes\n---\n')
    assert not await check_bot(tmp_path)
