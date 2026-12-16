"""Offline authoring checks. Never import Bot code or instantiate clients and stores."""
import ast
import asyncio
from pathlib import Path
import tomllib

import yaml

from cota.agent import Agent
from cota.delegation import DelegatedBotTool, discover_delegates, validate_delegation
from cota.evaluation.schema import load_cases, read_yaml
from cota.executor.environment import DEFAULT_DEPLOY, ExecutionEnvironment
from cota.executor.tools.registry import ToolPolicy, ToolRegistry
from cota.knowledge import KnowledgeSource
from cota.llm.factory import endpoint_value
from cota.llm.limits import request_limits
from cota.policy import PolicyIndex, PolicyTool
from cota.runtime.pi_bridge import PiBridge
from cota.runtime.pi_runtime import validate_runtime_selection


def _endpoints(path, dialogue, warnings):
    try:
        data = read_yaml(path)
    except (ValueError, yaml.YAMLError):
        # PyYAML diagnostics and even duplicate key names can contain secrets.
        raise ValueError('endpoints.yml: invalid YAML or duplicate key') from None
    if not isinstance(data, dict) or not isinstance(data.get('llms'), dict):
        raise ValueError('endpoints.yml: expected llms mapping')
    llms = data['llms']
    chat = llms.keys() - {'image-generate', 'image-understanding'}
    if not chat or ('llm' in dialogue and dialogue['llm'] not in chat):
        raise ValueError('endpoints.yml: llms must include the dialogue.llm chat model')
    for section in ('llms', 'embeddings'):
        models = data.get(section, {})
        if not isinstance(models, dict):
            raise ValueError(f'endpoints.yml: expected {section} mapping')
        for name, settings in models.items():
            label = f'endpoints.yml {section}.{name}'
            if not isinstance(settings, dict):
                raise ValueError(f'{label}: expected mapping')
            if section == 'llms' and name in chat:
                request_limits(settings)
            missing = []
            for key in ('model', 'apibase', 'key'):
                if settings.get(key) in ('', None):
                    missing.append(key)
                else:
                    endpoint_value(settings, key)
            if missing:
                warnings.append(f'{label} 待填写 {", ".join(missing)}')
    store = data.get('base_store', {})
    if not isinstance(store, dict) or str(store.get('type', 'memory')).lower() not in ('memory', 'sql'):
        raise ValueError('endpoints.yml: base_store.type must be memory or sql')
    return data


def _application(root):
    project = root / 'pyproject.toml'
    if project.exists():
        tomllib.loads(project.read_text(encoding='utf-8'))
    entry = root / 'app/main.py'
    if not entry.exists():
        return False
    if not entry.is_file():
        raise ValueError('app/main.py must be a Python file')
    for path in (root / 'app').rglob('*.py'):
        code = path.read_bytes()
        compile(code, str(path), 'exec')
        if path == entry:
            setup = next((fn for fn in reversed(ast.parse(code).body)
                          if isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)) and fn.name == 'setup'), None)
            if not isinstance(setup, ast.AsyncFunctionDef):
                raise ValueError('app/main.py must define async def setup(app)')
            args = setup.args
            count = len(args.posonlyargs) + len(args.args)
            if (not count and not args.vararg) or count - len(args.defaults) > 1 or None in args.kw_defaults:
                raise ValueError('app/main.py must accept setup(app)')
    return True


async def check_bot(root, parent=None):
    root = Path(root).resolve()
    warnings = []
    config = Agent.merge_agent_config(read_yaml(root / 'agent.yml'))
    dialogue = config['dialogue']
    validate_runtime_selection(dialogue)
    data = _endpoints(root / 'endpoints.yml', dialogue, warnings)
    deploy = config.get('deploy', DEFAULT_DEPLOY)
    env = ExecutionEnvironment.for_deployment(deploy, config.get('environment', {}), base_path=root)
    specs = discover_delegates(root)
    validate_delegation(parent, specs, dialogue, env.type)
    has_app = _application(root)
    if parent and has_app:
        warnings.append('委派执行不启动 app/main.py')
    if deploy == 'service' and env.type == 'machine':
        warnings.append('service 允许直接操作宿主机，请检查 environment.type')

    registry = ToolRegistry()
    policy = ToolPolicy(**config.get('tools', {}))
    registry.set_policy(policy)
    skills = []
    if (root / 'skills').is_dir():
        # Always use the trusted runtime, never an executable selected by the Bot.
        skills = await PiBridge(timeout=30).discover_skills(str(root), ['skills'])
        if not skills:
            warnings.append('Pi 未发现可见的 Skill，请检查 skills/ 及 description')
    directory = root / 'policy'
    index = PolicyIndex.build(directory)
    if index:
        index.validate_skills(item['name'] for item in skills)
        registry.register(PolicyTool(index))
        if index.manifest.embedding and index.manifest.embedding not in data.get('embeddings', {}):
            warnings.append('policy/POLICY.md 未找到对应的 embeddings 配置，将回退到 BM25')
    elif (directory / 'POLICY.md').is_file():
        raise ValueError('policy/POLICY.md: no Policy cases found')
    elif directory.is_dir() and any(p.suffix.lower() in ('.md', '.yml', '.yaml')
                                     and p.name.lower() != 'readme.md' for p in directory.iterdir()):
        warnings.append('缺少 policy/POLICY.md，运行时不会加载策略')
    if (directory / 'eval').exists():
        load_cases(directory / 'eval')
    knowledge = KnowledgeSource.load(root)
    if knowledge and not policy.is_allowed('query_knowledge'):
        warnings.append('已配置知识库，但 query_knowledge 未开放')
    for tool, endpoint in [('image_generate', 'image-generate'), ('image_understand', 'image-understanding')]:
        if tool in (policy.allow or ()) and policy.is_allowed(tool) and endpoint not in data['llms']:
            warnings.append(f'{tool} 缺少 endpoints.yml llms.{endpoint}')
    for spec in specs:
        registry.register(DelegatedBotTool(spec, deploy))
        if not policy.is_allowed(spec.name):
            warnings.append(f'bots/{spec.name} 未被 tools 策略允许')
        try:
            child_warnings = await check_bot(spec.path, deploy)
        except ValueError as exc:
            raise ValueError(f'bots/{spec.name}: {exc}') from exc
        warnings.extend(f'bots/{spec.name}: {message}' for message in child_warnings)
    try:
        registry.validate()
    except ValueError as exc:
        if not has_app or parent:
            raise
        warnings.append(f'{exc}，请确认应用在 setup 中注册了这些工具')
    return warnings


def run_check(args):
    try:
        warnings = asyncio.run(check_bot(Path(args.config).expanduser()))
    except SyntaxError as exc:
        raise SystemExit(f'检查失败 {exc.filename}:{exc.lineno} Python 语法错误') from None
    except yaml.YAMLError:
        raise SystemExit('检查失败，请检查 Bot YAML 格式') from None
    except (ValueError, OSError, RuntimeError, TypeError) as exc:
        raise SystemExit(f'检查失败 {exc}') from None
    for message in warnings:
        print(f'警告 {message}')
    if args.strict and warnings:
        raise SystemExit(1)
    print(f'结构检查通过 {args.config}（{len(warnings)} 条警告，未调用模型或启动应用）')
