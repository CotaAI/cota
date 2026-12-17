"""Public chat HTTP endpoints and upgrade to the Web channel's transport."""
import asyncio
from pathlib import Path
from urllib.parse import quote, unquote

from sanic import response
from sanic.exceptions import SanicException, ServiceUnavailable

from cota.channels.web.access import ExternalAccess, GuestAccess, load_access_factory

from .http import cursor

CLIENT_JS = Path(__file__).resolve().parents[1] / 'channels' / 'utils' / 'cota.js'


def resolve_access(agent, config_path, web_config, *, access, authenticate, authorize):
    web_enabled = web_config.get('enabled', False)
    if access is not None and (authenticate is not None or authorize is not None):
        raise ValueError('Pass access or authenticate/authorize callbacks, not both')
    factory = web_config.get('access_factory')
    if factory is not None and (access is not None or authenticate is not None or authorize is not None):
        raise ValueError('access_factory cannot be combined with explicit access callbacks')
    if web_enabled and access is None:
        if factory is not None:
            access = load_access_factory(factory, config_path)
        elif authenticate is not None or authorize is not None:
            access = ExternalAccess(authenticate, authorize)
        else:
            access = GuestAccess(Path(config_path) / '.cota' / 'web.key')
    if (web_enabled and (getattr(agent, 'dialogue', None) or {}).get('mode', 'direct') == 'group'
            and getattr(access, 'allow_guests', True)):
        raise ValueError('Group Web requires ExternalAccess with authentication and conversation membership checks; '
                         'GuestAccess sessions belong to one user')
    return access


def register_web_routes(app):
    application = app.ctx.application
    service = app.ctx.web_service
    agent = app.ctx.agent

    async def principal(request):
        header = request.headers.get('authorization', '')
        scheme, _, token = header.partition(' ')
        if scheme.lower() != 'bearer' or not token.strip():
            raise PermissionError('Bearer credential required')
        return await service.authenticate(token.strip())

    @app.post('/api/guests')
    async def create_guest(request):
        if not service.access.allow_guests:
            raise PermissionError('Use the configured identity provider')
        return response.json(await service.access.create_guest(), status=201)

    @app.post('/api/conversations')
    async def create_conversation(request):
        user_id = await principal(request)
        if not service.access.allow_guests:
            raise PermissionError('Create conversations in the surrounding application')
        session_id = await service.access.create_conversation(user_id)
        return response.json({'session_id': session_id}, status=201)

    @app.post('/api/conversations/<session_id>/files')
    async def upload_file(request, session_id):
        user_id = await principal(request)
        session_id = unquote(session_id, errors='strict')
        await service.authorize(user_id, session_id)
        if request.content_type.split(';', 1)[0].lower() != 'application/octet-stream':
            raise SanicException('Upload raw bytes as application/octet-stream', status_code=415)
        name = unquote(request.headers.get('x-file-name', ''), errors='strict')
        value = await asyncio.to_thread(agent.files.put, session_id, user_id, name, request.body)
        return response.json(value, status=201)

    @app.get('/api/conversations/<session_id>/files/<file_id>')
    async def download_file(request, session_id, file_id):
        user_id = await principal(request)
        session_id = unquote(session_id, errors='strict')
        await service.authorize(user_id, session_id)
        try:
            item = (await asyncio.to_thread(agent.files.references, session_id, [file_id]))[0]
            path = await asyncio.to_thread(agent.files.resolve, session_id, file_id)
        except FileNotFoundError:
            raise SanicException('File not found', status_code=404) from None
        # Recheck membership after disk I/O; never put the user's bearer in a URL.
        await service.authorize(user_id, session_id)
        value = await response.file(path, mime_type=item['mime_type'])
        value.headers['Content-Disposition'] = "attachment; filename=download; filename*=UTF-8''" + quote(item['name'], safe='')
        value.headers['Content-Security-Policy'] = "default-src 'none'; sandbox"
        value.headers['Referrer-Policy'] = 'no-referrer'
        return value

    @app.get('/api/conversations/<session_id>/messages')
    async def history(request, session_id):
        user_id = await principal(request)
        if 'recent' in request.args or 'before_sequence' in request.args:
            if 'after_sequence' in request.args or 'until_sequence' in request.args:
                raise ValueError('Backward paging cannot be combined with forward replay')
            page = await service.message_page(user_id, unquote(session_id, errors='strict'),
                before=cursor(request, 'before_sequence'), limit=cursor(request, 'limit', 50))
            return response.json(page)
        page = await service.history(user_id, unquote(session_id, errors='strict'),
            after=cursor(request, 'after_sequence', 0), limit=cursor(request, 'limit', 100),
            until=cursor(request, 'until_sequence'))
        return response.json(page)

    @app.post('/api/conversations/<session_id>/messages')
    async def submit(request, session_id):
        user_id = await principal(request)
        session_id = unquote(session_id, errors='strict')
        if request.content_type.split(';', 1)[0].strip().lower() != 'application/json':
            raise SanicException('Expected application/json', status_code=415)
        body = request.json
        if not isinstance(body, dict):
            raise ValueError('Expected a JSON object')
        if set(body) - {'text', 'message_id', 'mentioned', 'reply_to', 'attachments', 'context'}:
            raise ValueError('Allowed fields: text, message_id, mentioned, reply_to, attachments, context; identity comes from authorization')
        try:
            value = await service.submit(user_id, session_id, body.get('message_id'), body.get('text', ''),
                                         mentioned=body.get('mentioned', False), reply_to=body.get('reply_to'),
                                         attachments=body.get('attachments'),
                                         **({'context': body['context']} if 'context' in body else {}))
        except FileNotFoundError:
            raise SanicException('File not found in this conversation', status_code=404) from None
        except RuntimeError:
            # Shutdown may win while authorization or Store admission awaits.
            if not application.accepting_messages:
                raise ServiceUnavailable('Application is not accepting messages') from None
            raise
        location = f'/api/conversations/{quote(session_id, safe="")}/submissions/{quote(value["message_id"], safe="")}'
        return response.json(value, status=202, headers={'Location': location})

    @app.get('/api/conversations/<session_id>/submissions/<message_id>')
    async def receipt(request, session_id, message_id):
        user_id = await principal(request)
        value = await service.receipt(user_id, unquote(session_id, errors='strict'), unquote(message_id, errors='strict'))
        return response.json(value or {'error': 'not_found'}, status=200 if value else 404)

    @app.websocket('/ws')
    async def socket(request, ws):
        await service.transport.handle(ws)

    @app.get('/cota.js')
    async def client(request):
        return await response.file(CLIENT_JS, mime_type='application/javascript')
