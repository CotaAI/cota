"""CLI resource handling, with no real tunnel process or network requests."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from cota import __main__ as cli
from cota.cli.tunnel import register_tunnel_listener


@pytest.mark.parametrize('debug, expected', [(False, 'WARNING'), (True, 'DEBUG')])
def test_server_configures_logging_once(monkeypatch, debug, expected):
    import logging
    from cota.cli import main

    launch = Mock()
    configure = Mock()
    monkeypatch.setattr(main, 'run', launch)
    monkeypatch.setattr(main, 'configure_logging', configure)
    monkeypatch.setattr('sys.argv', ['cota', 'run', '--log', 'WARNING'] + (['--debug'] if debug else []))
    cli.main()
    configure.assert_called_once_with(getattr(logging, expected))
    launch.assert_called_once()
    assert launch.call_args.args[0].log == expected


@pytest.mark.parametrize('cert,key', [('cert.pem', None), (None, 'key.pem')])
def test_partial_tls_configuration_is_rejected(cert, key):
    with pytest.raises(ValueError, match='together'):
        cli.create_server_config(SimpleNamespace(host='localhost', port=5005, debug=False,
                                                ssl_cert=cert, ssl_key=key))


@pytest.mark.parametrize('provider, executable, url', [
    ('localhostrun', 'ssh', 'https://demo.lhr.life'),
    ('cloudflared', 'cloudflared', 'https://demo.trycloudflare.com'),
    ('ngrok', 'ngrok', 'https://demo.ngrok-free.app'),
])
async def test_tunnel_drains_output_after_url_and_reaps_process(monkeypatch, provider, executable, url):
    consumed = []
    async def output():
        for line in (url.encode() + b'\n', b'later output\n'):
            consumed.append(line)
            yield line
    process = SimpleNamespace(stdout=output(), returncode=None,
                              terminate=Mock(), wait=AsyncMock(), kill=Mock())
    monkeypatch.setattr(asyncio, 'create_subprocess_exec', AsyncMock(return_value=process))
    listeners = {}
    def listener(name):
        def register(fn):
            listeners[name] = fn
            return fn
        return register
    app = SimpleNamespace(ctx=SimpleNamespace(), listener=listener)
    register_tunnel_listener(app, 5005, provider)
    await listeners['after_server_start'](app, None)
    assert asyncio.create_subprocess_exec.await_args.args[0] == executable
    await asyncio.sleep(0)
    await listeners['after_server_stop'](app, None)
    assert len(consumed) == 2
    assert app.ctx.tunnel_url == url
    process.terminate.assert_called_once()
    process.wait.assert_awaited_once()
    assert app.ctx.tunnel_watcher.done()


async def test_tunnel_stop_kills_process_that_ignores_termination(monkeypatch):
    process = SimpleNamespace(returncode=None, terminate=Mock(), kill=Mock(),
                              wait=AsyncMock(side_effect=[TimeoutError, None]))
    listeners = {}
    app = SimpleNamespace(ctx=SimpleNamespace(tunnel_process=process),
        listener=lambda name: lambda fn: listeners.setdefault(name, fn))
    register_tunnel_listener(app, 5005)
    await listeners['after_server_stop'](app, None)
    process.kill.assert_called_once()
    assert process.wait.await_count == 2
