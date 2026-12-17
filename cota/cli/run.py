"""Load the Bot and start the selected Sanic service."""
import logging
import os
import ssl

import yaml

from cota import server
from cota.agent import Agent

from .common import configure_execution_logging, install_bot_dependencies
from .tunnel import register_tunnel_listener

logger = logging.getLogger(__name__)


def validate_ssl_files(cert_path: str, key_path: str) -> bool:
    """Validate SSL certificate and key files"""
    try:
        if not os.path.exists(cert_path):
            raise FileNotFoundError(f"SSL certificate file not found: {cert_path}")
        if not os.path.exists(key_path):
            raise FileNotFoundError(f"SSL key file not found: {key_path}")

        context = ssl.create_default_context(purpose=ssl.Purpose.CLIENT_AUTH)
        context.load_cert_chain(cert_path, keyfile=key_path)
        return True
    except (FileNotFoundError, ssl.SSLError) as e:
        raise ValueError(f"Invalid SSL configuration: {str(e)}")


def create_server_config(args):
    """Create server configuration including SSL settings"""
    server_config = {
        'host': args.host,
        'port': args.port,
        'debug': args.debug,
        'single_process': True  # Use single process mode to avoid worker issues
    }

    if bool(args.ssl_cert) != bool(args.ssl_key):
        raise ValueError('SSL certificate and key must be provided together')
    if args.ssl_cert:
        validate_ssl_files(args.ssl_cert, args.ssl_key)
        server_config['ssl'] = {'cert': args.ssl_cert, 'key': args.ssl_key}
    return server_config


def _load_channel_config(config_path: str) -> dict:
    """Deployment settings override each channel's agent.yml defaults."""
    channels = {}
    for filename in ('agent.yml', 'endpoints.yml'):
        config_file = os.path.join(config_path, filename)
        if not os.path.exists(config_file):
            continue
        with open(config_file, encoding='utf-8') as stream:
            config = yaml.safe_load(stream) or {}
        if not isinstance(config, dict) or not isinstance(config.get('channels', {}), dict):
            raise ValueError(f'{filename}: channels must be a mapping')
        for name, settings in config.get('channels', {}).items():
            if not isinstance(name, str) or not isinstance(settings, dict):
                raise ValueError(f'{filename}: channels entries must be named mappings')
            channels[name] = {**channels.get(name, {}), **settings}
    return channels


def run(args):
    install_bot_dependencies(args.config)
    agent = Agent.load_from_path(path=args.config)
    configure_execution_logging(agent, args)
    factory = server.create_app
    if getattr(args, 'chat_app', False):
        from cota.webapp import create_app
        factory = create_app
    app = factory(agent, config_path=args.config,
                  channel_config=_load_channel_config(args.config),
                  **({'workbench': True} if getattr(args, 'workbench', False) else {}))
    tunnel_type = getattr(args, 'tunnel', None)
    if tunnel_type:
        register_tunnel_listener(app, args.port, tunnel_type)
    for route in app.router.routes:
        path = '/' + route.path.lstrip('/')
        methods = ', '.join(sorted(route.methods))
        logger.debug('%s %s %s', f'{path:50s}', f'{methods:30s}', route.name)
    app.run(**create_server_config(args))
