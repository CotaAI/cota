"""Offline authoring checks. Never import Bot code or instantiate clients and stores."""
import ast
import asyncio
from pathlib import Path
import tomllib

import yaml

from cota.bot_loader import BotDefinition
from cota.endpoints import IMAGE_ENDPOINTS
from cota.executor.tools.extensions import extension_available
from cota.evaluation.schema import load_cases
from cota.runtime.pi_bridge import PiBridge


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
    warnings = []
    bot = BotDefinition.load(root, delegate_of=parent, warnings=warnings)
    root = bot.root
    registry = bot.tool_registry()
    has_app = _application(root)
    if parent and has_app:
        warnings.append('委派执行不启动 app/main.py')
    if bot.deploy == 'service' and bot.environment.type == 'machine':
        warnings.append('service 允许直接操作宿主机，请检查 environment.type')

    skills = []
    if (root / 'skills').is_dir():
        # Always use the trusted runtime, never an executable selected by the Bot.
        skills = await PiBridge(timeout=30).discover_skills(str(root), ['skills'])
        if not skills:
            warnings.append('Pi 未发现可见的 Skill，请检查 skills/ 及 description')
    directory = root / 'policy'
    index = bot.policy
    if index:
        index.validate_skills(item['name'] for item in skills)
        if index.manifest.embedding and index.manifest.embedding not in bot.endpoints.get('embeddings', {}):
            warnings.append('policy/POLICY.md 未找到对应的 embeddings 配置，将回退到 BM25')
    elif (directory / 'POLICY.md').is_file():
        raise ValueError('policy/POLICY.md: no Policy cases found')
    elif directory.is_dir() and any(p.suffix.lower() in ('.md', '.yml', '.yaml')
                                     and p.name.lower() != 'readme.md' for p in directory.iterdir()):
        warnings.append('缺少 policy/POLICY.md，运行时不会加载策略')
    if (directory / 'eval').exists():
        load_cases(directory / 'eval')
    policy = bot.tools
    if bot.knowledge and not policy.is_allowed('query_knowledge'):
        warnings.append('已配置知识库，但 query_knowledge 未开放')
    models = bot.endpoints['llms']
    for name in sorted(policy.allow or ()):
        if not policy.is_allowed(name) or extension_available(name, policy, knowledge=bot.knowledge, images=models):
            continue
        if name == 'query_knowledge':
            warnings.append('query_knowledge 缺少 knowledge/KNOWLEDGE.md')
        elif name in IMAGE_ENDPOINTS and IMAGE_ENDPOINTS[name] not in models:
            # Incomplete endpoints already have field-specific warnings.
            warnings.append(f'{name} 缺少 endpoints.yml llms.{IMAGE_ENDPOINTS[name]}')
    for spec in bot.delegates:
        if not policy.is_allowed(spec.name):
            warnings.append(f'bots/{spec.name} 未被 tools 策略允许')
        try:
            child_warnings = await check_bot(spec.path, bot.deploy)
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
