"""Create Bots and install the development Skill from the same release assets."""
import os
from pathlib import Path
import shutil

import yaml

from cota.delegation import validate_delegate_name
from cota.executor.environment import NATIVE_TOOLS
from cota.executor.tools.registry import RUNTIME_TOOLS
from cota.templates import builder_dir, template_files

TEMPLATES = ('conversation', 'task', 'application')


def _copy(source, target, *, render=True):
    if not source.is_dir():
        raise FileNotFoundError(f'Missing Cota resource: {source}')
    if target.resolve().is_relative_to(source.resolve()):
        raise ValueError('Choose a destination outside the template directory')
    for file in template_files(source):
        dest = target / file.relative_to(source)
        if render and dest.suffix == '.in':
            dest = dest.with_suffix('')
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(file, dest)


def create_bot(target, template, delegates=()):
    if template not in TEMPLATES:
        raise ValueError('Unknown Bot template')
    for name in delegates:
        validate_delegate_name(name)
        if name in NATIVE_TOOLS | RUNTIME_TOOLS | {'policy_guidance'}:
            raise ValueError(f'Reserved tool name: {name}')
    if len(set(delegates)) != len(delegates):
        raise ValueError('Duplicate delegate name')
    source = builder_dir() / 'assets/templates'
    root = Path(target).expanduser()
    root.mkdir(parents=True)  # Never merge with existing user files or follow a target symlink.
    try:
        def scaffold(path, profile):
            _copy(source / 'common', path)
            _copy(source / profile, path)
            shutil.copyfile(path / 'endpoints.example.yml', path / 'endpoints.yml')

        scaffold(root, template)
        for name in delegates:
            child = root / 'bots' / name
            child.mkdir(parents=True)
            scaffold(child, 'specialist')
        if delegates:
            manifest = root / 'agent.yml'
            config = yaml.safe_load(manifest.read_text(encoding='utf-8'))
            config['tools']['allow'].extend(delegates)
            manifest.write_text(yaml.safe_dump(config, allow_unicode=True, sort_keys=False), encoding='utf-8')
    except BaseException:
        shutil.rmtree(root, ignore_errors=True)
        raise
    return root


def init_project(args):
    if not args.directory:
        raise SystemExit('cota init: 请为模板指定新目录，如 cota init my-bot --template application')
    try:
        root = create_bot(args.directory, args.template or 'conversation', args.delegate)
    except (OSError, ValueError) as exc:
        raise SystemExit(f'cota init: {exc}') from exc
    print(f'已创建 {root}。填写各 Bot 的 endpoints.yml 后，在主目录运行 cota check --strict。')
    if args.template == 'task':
        print('个人任务模板已开启 machine，可操作宿主机。只在可信环境运行。')


def _skill(args):
    try:
        source = builder_dir()
        if args.action == 'path':
            print(source)
            return
        parent = Path(args.dest).expanduser() if args.dest else Path(
            os.environ.get('CODEX_HOME', '~/.codex')).expanduser() / 'skills'
        target = parent / source.name
        if target.resolve().is_relative_to(source):
            raise ValueError('Choose a destination outside the installed Skill')
        target.mkdir(parents=True)
        try:
            _copy(source, target, render=False)
        except BaseException:
            shutil.rmtree(target, ignore_errors=True)
            raise
        print(f'已安装 {target}。请重新启动 Codex。')
    except (OSError, ValueError) as exc:
        raise SystemExit(f'cota skill: {exc}') from exc


def add_authoring_parsers(subparsers, init):
    init.add_argument('directory', nargs='?', help='新 Bot 目录，省略时复制官方示例')
    init.add_argument('--template', choices=TEMPLATES, help='指定目录时默认 conversation')
    init.add_argument('--delegate', action='append', default=[], metavar='NAME', help='添加专业子 Bot，可重复')
    skill = subparsers.add_parser('skill', help='查看或安装官方 Codex 开发 Skill')
    skill.set_defaults(func=_skill, log='INFO')
    commands = skill.add_subparsers(dest='action', required=True)
    commands.add_parser('path', help='显示官方 Skill 所在目录')
    install = commands.add_parser('install', help='安装到 Codex，保留已有目录')
    install.add_argument('--dest', help='目标 skills 父目录，默认 $CODEX_HOME/skills 或 ~/.codex/skills')

    from cota.bot_check import run_check
    check = subparsers.add_parser('check', help='离线检查 Bot 结构，不运行应用或请求模型')
    check.add_argument('--config', default='.', help='Bot 目录')
    check.add_argument('--strict', action='store_true', help='将警告视为失败')
    check.set_defaults(func=run_check, log='WARNING')
