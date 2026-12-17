"""Compose a single Sanic listener for the configured channels and optional APIs."""
from uuid import uuid4

from sanic import Sanic, response

from cota.application import Application
from cota.channels.registry import validate_channels
from cota.channels.web.service import WebService
from cota.files import MAX_FILE_BYTES

from .http import MAX_MESSAGE_BYTES, parse_origin, register_middleware
from .lifecycle import register_lifecycle
from .sessions import register_sessions
from .web import register_web_routes, resolve_access


def _channels(config):
    channels = validate_channels({} if config is None else config)
    channels.setdefault('web', {'enabled': not bool(channels), 'transport': 'websocket'})
    if not any(value.get('enabled') for value in channels.values()):
        raise ValueError('cota run requires at least one enabled channel')
    web = channels['web']
    for obsolete in ('host', 'port'):
        if obsolete in web:
            raise ValueError(f'channels.web.{obsolete} was removed; use cota run --{obsolete}')
    if web.get('transport', 'websocket') not in ('auto', 'websocket'):
        raise ValueError('channels.web.transport supports websocket only')
    origins = web.get('cors_origins', [])
    if not isinstance(origins, list) or any(parse_origin(value) is None for value in origins):
        raise ValueError('channels.web.cors_origins must be a list of explicit http(s) origins without paths or wildcards')
    return channels


def _register_status(app, channels):
    application = app.ctx.application
    runner = app.ctx.runner
    service = app.ctx.web_service

    @app.get('/api/health')
    async def health(request):
        actual = runner.channel_manager.get_status() if runner.channel_manager else {}
        statuses = {name: {'enabled': True, 'running': bool(actual.get(name, {}).get('running')),
                          'error': 'channel_failed' if actual.get(name, {}).get('error') else None}
                    for name, settings in channels.items() if settings.get('enabled')}
        healthy = application.accepting_messages and all(v['running'] and not v['error'] for v in statuses.values())
        runtime = service.transport.status() if service and service.transport else {}
        return response.json({'success': healthy, 'bot': app.ctx.agent.name, 'channels': statuses, 'web': runtime}, status=200 if healthy else 503)

    @app.get('/version')
    async def version(request):
        from cota import __version__
        return response.json({'version': __version__})


def create_app(agent=None, config_path=None, *, channel_config=None, authenticate=None, authorize=None, access=None,
               channel_registry=None, session_api_authorize=None, diagnostics_api_authorize=None, workbench=False):
    if agent is None:
        raise ValueError('agent is required; load it with Agent.load_from_path before create_app')
    if session_api_authorize is not None and not callable(session_api_authorize):
        raise ValueError('session_api_authorize must be an application authorization callback')
    if diagnostics_api_authorize is not None and (session_api_authorize is None or not callable(diagnostics_api_authorize)):
        raise ValueError('diagnostics_api_authorize requires management authorization and a separate callback')
    config_path = config_path or getattr(agent, 'config_path', None) or './'
    channels = _channels(channel_config)
    web_config = channels['web']
    access = resolve_access(agent, config_path, web_config, access=access, authenticate=authenticate,
                            authorize=authorize)
    application = Application(agent, channels=channels,
                              concurrency=web_config.get('concurrency', 8),
                              max_pending=web_config.get('max_pending', 256),
                              channel_registry=channel_registry)
    service = WebService(application, access=access) if web_config.get('enabled') else None

    app = Sanic('cota-' + uuid4().hex[:8])
    app.config.REQUEST_MAX_SIZE = MAX_FILE_BYTES
    app.config.WEBSOCKET_MAX_SIZE = MAX_MESSAGE_BYTES
    app.config.WEBSOCKET_PING_INTERVAL = 20
    app.config.WEBSOCKET_PING_TIMEOUT = 20
    app.ctx.application = application
    app.ctx.agent, app.ctx.runner, app.ctx.web_service = agent, application.runner, service
    app.ctx.config_path = config_path
    app.ctx.shutdown_task = None
    app.ctx.debug_viewer = None

    application.prepare_channels().mount_http(app)
    register_middleware(app, set(web_config.get('cors_origins', [])))
    register_lifecycle(app, workbench=workbench)
    _register_status(app, channels)
    if session_api_authorize is not None:
        register_sessions(app, session_api_authorize, diagnostics_api_authorize)
    if service is not None:
        register_web_routes(app)
    return app
