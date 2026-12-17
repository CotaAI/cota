"""CLI command registration and dispatch."""
import argparse
import asyncio
import logging

from cota import __version__
from cota.annotation_cli import add_annotation_parser
from cota.authoring import add_authoring_parsers
from cota.evaluation.cli import add_eval_parser

from .common import configure_logging
from .init import init
from .run import run
from .shell import shell


def _run_server(args):
    if args.debug:
        args.log = 'DEBUG'
    configure_logging(getattr(logging, args.log.upper(), logging.INFO))
    run(args)


def _run_shell(args):
    # Shell debug enables the workbench without changing the console level.
    configure_logging(getattr(logging, args.log.upper(), logging.INFO))
    return asyncio.run(shell(args))


def _log_option(parser):
    parser.add_argument('--log', default='INFO', help='Set the logging level')


def _debug_options(parser):
    parser.add_argument('--workbench', action='store_true', help="打开本地 Cota 工作台，不额外采集模型诊断")
    parser.add_argument('--debug', action='store_true', help="打开 Cota 工作台，并采集模型诊断和执行日志")


def _add_run(subparsers):
    parser = subparsers.add_parser(
        'run', formatter_class=argparse.ArgumentDefaultsHelpFormatter, help='Starts a cota server.')
    parser.add_argument('--host', default='0.0.0.0', help="Host to run the service")
    parser.add_argument('--port', default=5005, type=int, help="Port to run the service")
    parser.add_argument('--config', default='./', help="agent config")
    parser.add_argument('--chat-app', action='store_true', help="Enable the optional chat application at /chat/ (requires Web channel)")
    _debug_options(parser)
    _log_option(parser)
    parser.add_argument('--ssl-cert', help="SSL certificate file path")
    parser.add_argument('--ssl-key', help="SSL private key file path")
    parser.add_argument(
        '--tunnel',
        nargs='?',
        const='localhostrun',
        default=None,
        choices=['localhostrun', 'cloudflared', 'ngrok'],
        help="Expose bot via public tunnel. Options: localhostrun (default, SSH-based), cloudflared (Cloudflare), ngrok. Use --chat-app to enable the browser interface."
    )
    parser.set_defaults(func=_run_server)


def _add_shell(subparsers):
    parser = subparsers.add_parser(
        'shell', formatter_class=argparse.ArgumentDefaultsHelpFormatter, help='Interacting with cota by commandline.')
    parser.add_argument('--config', default='./', help='agent config path')
    _log_option(parser)
    _debug_options(parser)
    parser.set_defaults(func=_run_shell)


def _add_workbench(subparsers):
    workbench = subparsers.add_parser('workbench', help='打开 Cota 工作台，只读查看已有 Bot 会话')
    workbench.add_argument('--config', default='./', help='Bot 配置目录')
    workbench.add_argument('--session', help='打开时选中的会话')

    def run_workbench(args):
        from cota.debug.server import serve_stored
        try:
            asyncio.run(serve_stored(args.config, args.session))
        except KeyboardInterrupt:
            pass
        except (OSError, ValueError) as exc:
            workbench.exit(1, f'Cota 工作台：{exc}\n')

    workbench.set_defaults(func=run_workbench, log='INFO')


def create_argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog='cota', formatter_class=argparse.ArgumentDefaultsHelpFormatter,
        description='cota command line interface.')
    parser.add_argument('--version', action='store_true', default=argparse.SUPPRESS,
                        help='Print installed cota version')
    commands = parser.add_subparsers(help='cota commands')
    _add_run(commands)
    _add_shell(commands)
    _add_workbench(commands)

    project = commands.add_parser(
        'init', formatter_class=argparse.ArgumentDefaultsHelpFormatter, help='Initialize a new cota project.')
    _log_option(project)
    project.set_defaults(func=init)
    add_authoring_parsers(commands, project)
    add_annotation_parser(commands)
    add_eval_parser(commands)
    return parser


def main():
    args = create_argument_parser().parse_args()
    if hasattr(args, 'func'):
        level = getattr(logging, args.log.upper())
        if args.func not in (_run_server, _run_shell):
            configure_logging(level)
        args.func(args)
    elif hasattr(args, 'version'):
        print(f"Cota version: {__version__}")
