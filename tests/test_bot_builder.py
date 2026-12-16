"""Release contract for the Codex Skill, CLI and the Bots that they produce."""
import asyncio
import json
from pathlib import Path
import re
import subprocess
import sys

import pytest
import yaml

from cota import Agent, Application, __main__ as cli
from cota.authoring import TEMPLATES, create_bot
from cota.bot_check import check_bot
from cota.evaluation.schema import load_cases
from cota.policy import PolicyIndex
from cota.retrieval.chunker import parse_frontmatter
from cota.templates import builder_dir, template_files
from tests.test_bot_delegation import call, local_model, reply, sse


def command(*args):
    parsed = cli.create_argument_parser().parse_args(list(map(str, args)))
    parsed.func(parsed)


def configure(bot, url='https://model.invalid/v1', model='test'):
    path = bot / 'endpoints.yml'
    data = yaml.safe_load(path.read_text())
    data['llms']['default'].update(key='offline-test-only', apibase=url, model=model)
    path.write_text(yaml.safe_dump(data))


def test_official_skill_is_self_contained_and_install_never_overwrites(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv('CODEX_HOME', str(tmp_path))
    command('skill', 'path')
    source = builder_dir()
    assert Path(capsys.readouterr().out.strip()) == source
    command('skill', 'install')
    installed = tmp_path / 'skills/building-cota-bots'
    for file in template_files(source):
        assert file.read_bytes() == (installed / file.relative_to(source)).read_bytes()
    assert not list(installed.rglob('endpoints.yml'))
    sample = yaml.safe_load((installed / 'assets/templates/common/endpoints.example.yml').read_text())
    assert sample['llms']['default'] == {'type': 'openai', 'key': '', 'apibase': '', 'model': ''}
    skill = installed / 'SKILL.md'
    assert list(installed.rglob('SKILL.md')) == [skill]
    meta, body = parse_frontmatter(skill.read_text())
    assert set(meta) == {'name', 'description'} and meta['name'] == installed.name
    assert 'Cota' in meta['description'] and all(t in body for t in TEMPLATES)
    ui = yaml.safe_load((installed / 'agents/openai.yaml').read_text())['interface']
    assert '$' + installed.name in ui['default_prompt']
    for doc in (skill, *(installed / 'references').glob('*.md')):
        assert 'TODO' not in doc.read_text()
        for link in re.findall(r'\]\(([^)]+)\)', doc.read_text()):
            path = (doc.parent / link).resolve()
            assert path.is_relative_to(installed.resolve()) and path.exists(), link
    skill.write_text('user edits')
    with pytest.raises(SystemExit):
        command('skill', 'install', '--dest', installed.parent)
    assert skill.read_text() == 'user edits'


@pytest.mark.parametrize('template', TEMPLATES)
def test_cli_builds_shareable_bots_and_checks_without_starting(tmp_path, template, capsys):
    root = tmp_path / 'new bot'
    command('init', root, '--template', template, '--delegate', 'review', '--delegate', 'verify')
    for path in (root, root / 'bots/review', root / 'bots/verify'):
        assert (path / 'endpoints.example.yml').read_bytes() == (path / 'endpoints.yml').read_bytes()
        assert 'endpoints.yml' in (path / '.gitignore').read_text()
    assert not list(root.rglob('*.in'))
    command('check', '--config', root)
    with pytest.raises(SystemExit) as exc:
        command('check', '--config', root, '--strict')
    assert exc.value.code == 1
    for path in (root, root / 'bots/review', root / 'bots/verify'):
        configure(path)
    command('check', '--strict', '--config', root)
    assert 'offline-test-only' not in capsys.readouterr().out
    assert not list(root.rglob('workspace')) and not list(root.rglob('.cota'))
    with pytest.raises(SystemExit):
        command('init', root)
    assert 'offline-test-only' in (root / 'endpoints.yml').read_text()
    agent = Agent.load_from_path(str(root))
    try:
        assert agent.environment.type == ('machine' if template == 'task' else 'none')
        assert agent.get_tool_registry().is_allowed('review')
        agent.get_tool_registry().validate()
    finally:
        asyncio.run(agent.cleanup())
        agent.store.engine.dispose()
        agent.user_memory._engine.dispose()


def test_default_conversation_and_safe_argv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    command('init', 'demo')
    index = PolicyIndex.build(tmp_path / 'demo/policy')
    assert index.search('制定计划')[1] == 1
    assert len(load_cases('demo/policy/eval')) == 2
    for args in (['--template', 'task'], ['bad', '--delegate', '../escape'], ['bad', '--delegate', 'read'],
                 ['bad', '--delegate', 'test', '--delegate', 'test']):
        with pytest.raises(SystemExit):
            command('init', *args)
    assert list(tmp_path.iterdir()) == [tmp_path / 'demo']


def test_check_does_not_execute_app_or_read_credentials_into_errors(tmp_path):
    root = create_bot(tmp_path / 'app', 'application')
    entry = root / 'app/main.py'
    entry.write_text("raise RuntimeError('unexpected import')\nasync def setup(app): pass\n")
    command('check', '--config', root)
    assert not (entry.parent / '__pycache__').exists()
    for code in ('def setup(app): pass', 'async def setup(): pass', 'async def setup(a,b): pass', 'pass'):
        entry.write_text(code)
        with pytest.raises(SystemExit, match='setup'):
            command('check', '--config', root)
    entry.write_text('async def setup(app): pass')
    for value in ('llms: [offline-test-only', 'offline-test-only: 1\noffline-test-only: 2'):
        (root / 'endpoints.yml').write_text(value)
        with pytest.raises(SystemExit, match='endpoints.yml') as error:
            command('check', '--config', root)
        assert 'offline-test-only' not in str(error.value)


async def test_check_uses_pi_policy_eval_and_delegate_contracts(tmp_path):
    root = create_bot(tmp_path / 'demo', 'conversation', ['review'])
    skill = root / 'skills/clarify/SKILL.md'
    original = skill.read_text()
    skill.write_text('missing frontmatter')
    with pytest.raises(ValueError, match='Unknown policy Skill'):
        await check_bot(root)
    skill.write_text(original)
    file = root / 'policy/eval/data.yml'
    file.write_text('bad: true')
    with pytest.raises(ValueError, match='policies'):
        await check_bot(root)
    file.unlink()
    file.parent.rmdir()
    child = root / 'bots/review'
    (child / 'agent.yml').write_text('dialogue: {mode: group}')
    with pytest.raises(ValueError, match='direct'):
        await check_bot(root)
    (child / 'agent.yml').write_text('environment: {type: none}')
    (root / 'bots/second.yml').write_text('path: review')
    assert any('second' in item for item in await check_bot(root))


def test_task_artifact_validation(tmp_path):
    root = create_bot(tmp_path / 'task', 'task')
    script = root / 'skills/deliver/scripts/verify.py'
    work = root / 'workspace'
    work.mkdir()
    for file, data, valid in [('成果.md', '内容', True), ('empty.md', ' ', False), ('../outside.md', 'x', False)]:
        (work / file).write_text(data)
        result = subprocess.run([sys.executable, script, file], cwd=work, capture_output=True, text=True)
        assert (result.returncode == 0) == valid
        if valid:
            assert json.loads(result.stdout) == {'path': str((work / file).resolve()), 'bytes': len(data.encode())}


async def test_generated_application_reads_live_context_and_delegates_through_pi(tmp_path):
    root = create_bot(tmp_path / 'team', 'application', ['review'])
    requests = []

    async def respond(request):
        body = await request.json()
        requests.append(body)
        if body['model'] == 'review':
            return sse(reply('复核完成'))
        outputs = [m for m in body['messages'] if m['role'] == 'tool']
        if not outputs:
            return sse(call('get_app_context', {'name': 'status'}))
        if len(outputs) == 1:
            return sse(call('review', {'task': '复核运行时长字段'}))
        return sse(reply('运行正常，已复核。'))

    async with local_model(respond) as url:
        configure(root, url, 'primary')
        configure(root / 'bots/review', url, 'review')
        agent = Agent.load_from_path(str(root))
        async with Application(agent) as app:
            result = await (await app.submit(user_id='alice', session_id='parent', text='检查并复核')).wait()
            assert result['receipt']['status'] == 'completed'
            assert [r['model'] for r in requests] == ['primary', 'primary', 'review', 'primary']
            assert 'uptime_seconds' in str(requests[1]['messages'])
            assert '复核完成' in str(requests[-1]['messages'])
            assert '检查并复核' not in str(requests[2]['messages'])
            trace = await app.store.trace('parent', result['receipt']['run_id'])
            assert [item['tool'] for item in trace['calls']] == ['get_app_context', 'review']
            ref = trace['calls'][1]['delegation']
            assert (await app.store.trace(ref['session_id'], ref['run_id']))['status'] == 'completed'
        assert not app.context.list()


@pytest.mark.parametrize('profile', ['conversation', 'task'])
async def test_generated_bot_executes_its_advertised_tools(tmp_path, profile):
    root = create_bot(tmp_path / profile, profile)
    steps = {
        'conversation': [('policy_guidance', {'scenario': '制定计划'}),
                         ('read', {'path': str(root / 'skills/clarify/SKILL.md')})],
        'task': [('write', {'path': 'result.md', 'content': '# 结果'}),
                 ('send_message', {'paths': ['result.md'], 'text': '已完成'})],
    }[profile]
    seen = []

    async def respond(request):
        body = await request.json()
        seen.append(body)
        if len(seen) <= len(steps):
            return sse(call(*steps[len(seen) - 1]))
        return sse(reply('完成'))

    async with local_model(respond) as url:
        configure(root, url)
        async with Application(Agent.load_from_path(str(root))) as app:
            result = await (await app.submit(user_id='a', session_id='test', text='请帮我')).wait()
            trace = await app.store.trace('test', result['receipt']['run_id'])
            assert [item['tool'] for item in trace['calls']] == [name for name, _ in steps]
            assert all(item['status'] == 'success' for item in trace['calls'])
            if profile == 'conversation':
                assert '目标和时间已知' in str(seen[1]['messages'])
                assert '最有用的问题' in str(seen[2]['messages'])
            else:
                assert (root / 'workspace/result.md').read_text() == '# 结果'
                files = [file for event in await app.store.history('test')
                         for file in event['payload'].get('attachments', [])]
                assert [file['name'] for file in files] == ['result.md']


async def test_check_warns_about_unavailable_capabilities_and_rejects_native_tool_policy(tmp_path):
    root = create_bot(tmp_path / 'bot', 'application')
    configure(root)
    config = root / 'agent.yml'
    config.write_text('deploy: service\ntools: {allow: [group:image]}')
    warnings = await check_bot(root)
    assert any('service' in item for item in warnings)
    assert any('llms.image-generate' in item for item in warnings)
    assert any('llms.image-understanding' in item for item in warnings)
    config.write_text('tools: {allow: [bash]}')
    with pytest.raises(ValueError, match='environment'):
        await check_bot(root)
