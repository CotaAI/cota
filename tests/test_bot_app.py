"""A Bot entry point belongs to one running Application."""
import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from cota import Application
from cota.cli import shell as cli
from cota.channels.cmdline import CmdlineChannel


@pytest.fixture
def entry(mock_agent):
    mock_agent.cleanup = AsyncMock()
    path = Path(mock_agent.config_path) / 'app' / 'main.py'
    path.parent.mkdir()
    return path


async def test_relative_imports_per_instance_and_lifo(mock_agent, entry):
    entry.with_name('camera.py').write_text('state = []')
    entry.write_text('''
from .camera import state
async def setup(app):
    assert not app.accepting_messages
    app.state = state
    app.package = __package__
    async def disconnect():
        from .camera import state
        state.append('disconnect')
    app.on_close(disconnect)
    app.on_close(lambda: state.append('stop'))
    state.append('setup')
''')
    other = SimpleNamespace(config_path=mock_agent.config_path, cleanup=AsyncMock(), async_setup=AsyncMock())
    first, second = Application(mock_agent), Application(other)
    first.prepare_channels()
    assert not hasattr(first, 'state')
    async with first, second:
        await first.start()
        assert first.root == entry.parents[1].resolve()
        assert first.state == second.state == ['setup']
        assert first.state is not second.state
        assert first.package != second.package
        await asyncio.gather(first.close(), first.close())
        assert first.state == ['setup', 'stop', 'disconnect']
        assert second.state == ['setup']
        assert second.package in sys.modules
    assert not any(k.startswith((first.package, second.package)) for k in sys.modules)
    mock_agent.cleanup.assert_awaited_once()


@pytest.mark.parametrize('source,error', [
    ('pass', 'setup'),
    ('def setup(app): pass', 'setup'),
    ('async def setup(): pass', 'setup'),
    ('import nonexistent_cota_test_package', 'nonexistent_cota_test_package'),
])
async def test_invalid_entry_stops_before_channels(mock_agent, entry, source, error):
    entry.write_text(source)
    app = Application(mock_agent)
    app.runner.start = AsyncMock()
    with pytest.raises((ValueError, ModuleNotFoundError), match=error):
        await app.start()
    app.runner.start.assert_not_awaited()
    mock_agent.cleanup.assert_awaited_once()


async def test_rollback_is_bounded_and_preserves_original_error(mock_agent, entry):
    entry.write_text('''
import asyncio
async def setup(app):
    app.steps = []
    app.on_close(lambda: app.steps.append('closed'))
    app.on_close(lambda: 1 / 0)
    app.on_close(asyncio.Event().wait)
    raise RuntimeError("setup failed")
''')
    app = Application(mock_agent)
    app.runner.shutdown_timeout = .02
    with pytest.raises(RuntimeError, match='setup failed'):
        await asyncio.wait_for(app.start(), 2)
    assert app.steps == ['closed'] and not app.accepting_messages
    mock_agent.cleanup.assert_awaited_once()


@pytest.mark.parametrize('close', [True, False])
async def test_cancel_during_setup_releases_partial_state(mock_agent, entry, close):
    entry.write_text('''
import asyncio
async def setup(app):
    app.on_close(app.released.set)
    app.started.set()
    await asyncio.Event().wait()
''')
    app = Application(mock_agent)
    app.released, app.started = asyncio.Event(), asyncio.Event()
    task = asyncio.create_task(app.start())
    await asyncio.wait_for(app.started.wait(), 2)
    if close:
        await asyncio.wait_for(app.close(), 2)
    else:
        task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert app.released.is_set()


@pytest.mark.parametrize('scheduled', [True, False])
async def test_shell_owns_setup_and_shutdown(mock_agent, entry, scheduled, monkeypatch):
    entry.write_text('''
async def setup(app):
    app.agent.steps.append('setup')
    app.on_close(lambda: app.agent.steps.append('closed'))
''')
    mock_agent.steps = []
    mock_agent.scheduler_enabled = scheduled
    async def read(channel):
        mock_agent.steps.append('input')
        return '/stop'
    monkeypatch.setattr(cli.Agent, 'load_from_path', lambda **kw: mock_agent)
    monkeypatch.setattr(CmdlineChannel, '_read_input', read)
    monkeypatch.setattr(cli, '_start_scheduler', AsyncMock(return_value=None))
    await cli.shell(SimpleNamespace(config=mock_agent.config_path, debug=False))
    assert mock_agent.steps == ['setup', 'input', 'closed']
    mock_agent.cleanup.assert_awaited_once()


async def test_competing_apps_do_not_duplicate_setup(mock_agent, entry):
    entry.write_text('async def setup(app): app.agent.starts += 1')
    mock_agent.starts = 0
    async with Application(mock_agent):
        with pytest.raises(RuntimeError, match='already belongs'):
            await Application(mock_agent).start()
        assert mock_agent.starts == 1
        mock_agent.cleanup.assert_not_awaited()
    mock_agent.cleanup.assert_awaited_once()
