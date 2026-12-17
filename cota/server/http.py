"""HTTP parameter parsing, request limits, origins and public error responses."""
import asyncio
import logging
from urllib.parse import urlsplit

from sanic import response
from sanic.exceptions import SanicException, ServiceUnavailable

from cota.application import ApplicationUnavailable
from cota.inputs import InputConflict
from cota.runtime.pi_runtime import RunInProgress

logger = logging.getLogger(__name__)
MAX_MESSAGE_BYTES = 256 * 1024


def parse_origin(value):
    if not isinstance(value, str) or not value or any(c.isspace() for c in value):
        return None
    try:
        parsed = urlsplit(value)
        if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.username is not None
                or parsed.password is not None or parsed.path or parsed.query or parsed.fragment):
            return None
        parsed.port  # reject malformed/out-of-range ports
        return parsed
    except ValueError:
        return None


def cursor(request, name, default=None):
    value = request.args.get(name)
    if value is None:
        return default
    if not value.isascii() or not value.isdecimal() or len(value) > 20:
        raise ValueError(f'{name} must be a nonnegative integer')
    return int(value)


def register_middleware(app, allowed_origins):
    application = app.ctx.application

    @app.middleware('request')
    async def check_origin(request):
        if not request.path.endswith('/files'):
            length = request.headers.get('content-length', '')
            if len(request.body) > MAX_MESSAGE_BYTES or (length.isdecimal() and int(length) > MAX_MESSAGE_BYTES):
                raise SanicException('Request exceeds 256 KiB', status_code=413)
        if request.path.startswith('/channels/'):
            if request.method == 'POST' and not application.accepting_messages:
                raise ServiceUnavailable('Application is not accepting messages')
            return  # Platform callbacks own their signature/authentication policy.
        if request.path.startswith('/debug/'):
            return  # Debug viewer has its own token-based access control.
        origin = request.headers.get('origin')
        if origin:
            parsed = parse_origin(origin)
            # Scheme-independent host match supports TLS-terminating proxies.
            same_host = parsed is not None and parsed.netloc == request.host
            if not same_host and origin not in allowed_origins:
                return response.json({'error': 'origin_not_allowed'}, status=403)
        if request.method == 'OPTIONS':
            return response.empty(status=204)
        if request.method == 'POST' and not application.accepting_messages:
            raise ServiceUnavailable('Application is not accepting messages')

    @app.middleware('response')
    async def response_headers(request, result):
        result.headers['Cache-Control'] = 'no-store'
        result.headers['X-Content-Type-Options'] = 'nosniff'
        origin = request.headers.get('origin')
        if not request.path.startswith('/channels/') and origin and origin in allowed_origins:
            result.headers['Access-Control-Allow-Origin'] = origin
            result.headers['Vary'] = 'Origin'
            result.headers['Access-Control-Allow-Headers'] = 'Authorization, Content-Type, X-File-Name'
            result.headers['Access-Control-Allow-Methods'] = 'GET, POST, OPTIONS'
            result.headers['Access-Control-Expose-Headers'] = 'Location, Retry-After'

    @app.exception(InputConflict, RunInProgress)
    async def conflict(request, error):
        code = 'input_conflict' if isinstance(error, InputConflict) else 'run_in_progress'
        return response.json({'error': code, 'message': str(error)}, status=409)

    @app.exception(asyncio.QueueFull)
    async def busy(request, error):
        return response.json({'error': 'busy', 'message': 'Please retry with the same message_id'},
                             status=429, headers={'Retry-After': '1'})

    @app.exception(PermissionError)
    async def forbidden(request, error):
        return response.json({'error': 'unauthorized', 'message': 'Authentication or conversation access denied'}, status=403)

    @app.exception(ValueError)
    async def invalid(request, error):
        return response.json({'error': 'invalid_request', 'message': str(error)}, status=400)

    @app.exception(Exception)
    async def http_error(request, error):
        status = (503 if isinstance(error, ApplicationUnavailable) else
                  error.status_code if isinstance(error, SanicException) else 500)
        codes = {400: 'invalid_request', 404: 'not_found', 405: 'method_not_allowed',
                 408: 'request_timeout', 413: 'payload_too_large', 415: 'unsupported_media_type',
                 503: 'not_ready'}
        code = codes.get(status, 'internal_error' if status >= 500 else 'http_error')
        if status >= 500 and status != 503:
            logger.exception('Public HTTP request failed')
        return response.json({'error': code}, status=status,
                             headers=error.headers if isinstance(error, SanicException) else None)
