"""Shared CLI setup for service and terminal runs."""
import logging
import os
import shutil
import subprocess
import sys

logger = logging.getLogger(__name__)


def install_bot_dependencies(config_path):
    """Auto-install bot requirements.txt if present, using uv or pip."""
    if os.path.isfile(os.path.join(config_path, 'pyproject.toml')):
        return  # The project environment is managed by its owner (e.g. uv sync).
    requirements = os.path.join(config_path, 'requirements.txt')
    if not os.path.isfile(requirements):
        return

    if sys.prefix == sys.base_prefix:
        logger.warning(
            'Bot has dependencies (%s) but no virtual environment is active. '
            'Recommended setup:\n'
            '  uv venv --python 3.12 && source .venv/bin/activate\n'
            '  uv pip install cota\n'
            'This keeps bot dependencies isolated from system packages. '
            'See https://docs.astral.sh/uv/getting-started/installation/',
            requirements,
        )
        return

    uv = shutil.which('uv')
    if uv:
        cmd = [uv, 'pip', 'install', '-r', requirements]
    else:
        logger.info(
            'uv not found, falling back to pip. '
            'Install uv for faster dependency management: '
            'https://docs.astral.sh/uv/getting-started/installation/',
        )
        cmd = [sys.executable, '-m', 'pip', 'install', '-r', requirements]
    logger.info('Installing bot dependencies from %s', requirements)
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        logger.warning('Failed to install bot dependencies: %s', result.stderr.strip())
    else:
        for line in result.stdout.strip().splitlines()[-3:]:
            logger.info(line)


def configure_execution_logging(agent, args):
    if getattr(args, 'debug', False):
        path = agent.store.enable_debug_log(os.path.join(agent.workspace_path, 'debug', 'execution.log'))
        sys.stderr.write(f'完整执行日志：{path}\n')
        sys.stderr.flush()


def configure_logging(log_level=logging.INFO):
    root = logging.getLogger()
    root.setLevel(log_level)
    if not root.handlers:
        root.addHandler(logging.StreamHandler())
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    for handler in root.handlers:
        handler.setFormatter(formatter)
        handler.setLevel(log_level)
    # Provider request bodies belong in Debug diagnostics, not scattered HTTP logs.
    for name in ('openai', 'httpx', 'httpcore'):
        logging.getLogger(name).setLevel(logging.WARNING)
