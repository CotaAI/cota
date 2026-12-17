"""Opt-in management endpoints. Diagnostics require an additional grant."""
import asyncio
from inspect import isawaitable
from urllib.parse import unquote

from sanic import response

from .http import cursor


async def _require_access(authorize, request, message):
    allowed = authorize(request)
    if isawaitable(allowed):
        allowed = await allowed
    if allowed is not True:
        raise PermissionError(message)


def register_sessions(app, session_api_authorize, diagnostics_api_authorize):
    from cota.workbench import dialogue_page, policy_draft

    agent = app.ctx.agent

    @app.middleware('request')
    async def authorize_session_reads(request):
        if request.path == '/api/sessions' or request.path.startswith('/api/sessions/'):
            await _require_access(session_api_authorize, request, 'Management access denied')

    @app.get('/api/sessions')
    async def list_sessions(request):
        return response.json(await agent.store.session_page(
            after=request.args.get('after'), limit=cursor(request, 'limit', 100),
            order=request.args.get('order', 'id')))

    @app.get('/api/sessions/<session_id>')
    async def get_session(request, session_id):
        session_id = unquote(session_id, errors='strict')
        metadata = await agent.store.session_metadata(session_id)
        if metadata is None:
            return response.json({'error': 'not_found'}, status=404)
        return response.json(metadata)

    @app.get('/api/sessions/<session_id>/events')
    async def list_session_events(request, session_id):
        session_id = unquote(session_id, errors='strict')
        after = cursor(request, 'after', 0)
        limit = cursor(request, 'limit', 100)
        headers = await agent.store.event_headers(session_id, after_sequence=after, limit=limit,
                                                 run_id=request.args.get('run_id'))
        return response.json({'events': headers,
                              'cursor': headers[-1]['sequence'] if headers else after,
                              'has_more': len(headers) == limit})

    @app.get('/api/sessions/<session_id>/events/<sequence>')
    async def get_session_event(request, session_id, sequence):
        session_id = unquote(session_id, errors='strict')
        if not sequence.isdecimal():
            raise ValueError('sequence must be a positive integer')
        sequence = int(sequence)
        if sequence < 1:
            raise ValueError('sequence must be a positive integer')
        events = await agent.store.events(session_id, after_sequence=sequence - 1, limit=1)
        if not events or events[0]['sequence'] != sequence:
            return response.json({'error': 'not_found'}, status=404)
        return response.json(events[0])

    @app.get('/api/sessions/<session_id>/history')
    async def session_history(request, session_id):
        session_id = unquote(session_id, errors='strict')
        limit = cursor(request, 'limit', 100)
        messages = await agent.store.history(
            session_id, include_execution='include_execution' in request.args,
            offset=cursor(request, 'offset', 0), limit=limit)
        return response.json({'messages': messages, 'has_more': len(messages) == limit})

    @app.get('/api/sessions/<session_id>/dialogue')
    async def list_dialogue(request, session_id):
        return response.json(await dialogue_page(agent.store, unquote(session_id, errors='strict'),
                             before=cursor(request, 'before'), after=cursor(request, 'after'),
                             limit=cursor(request, 'limit', 50)))

    @app.get('/api/sessions/<session_id>/runs/<run_id>')
    async def get_session_run(request, session_id, run_id):
        session_id = unquote(session_id, errors='strict')
        metadata = await agent.store.run_metadata(session_id, run_id)
        if metadata is None:
            return response.json({'error': 'not_found'}, status=404)
        return response.json({'run_id': run_id, **metadata})

    @app.get('/api/sessions/<session_id>/runs/<run_id>/trace')
    async def get_session_trace(request, session_id, run_id):
        session_id = unquote(session_id, errors='strict')
        return response.json(await agent.store.trace(session_id, run_id))

    @app.get('/api/sessions/<session_id>/export')
    async def export_session_data(request, session_id):
        session_id = unquote(session_id, errors='strict')
        try:
            run_ids = request.get_args(keep_blank_values=True).getlist('run_id', [])
            document, source = await policy_draft(agent.store, session_id, run_ids)
        except LookupError:
            return response.json({'error': 'not_found'}, status=404)
        if request.args.get('format') == 'yaml':
            from cota.annotation_files import worksheet_text
            return response.text(await asyncio.to_thread(worksheet_text, document, source),
                                 content_type='text/yaml; charset=utf-8')
        return response.json(document)

    if diagnostics_api_authorize is not None:
        _register_diagnostics(app, diagnostics_api_authorize)


def _register_diagnostics(app, authorize):
    from cota.debug.inspector import Inspector, ModelDiagnosticsUnavailable

    @app.get('/api/sessions/<session_id>/diagnostics/<kind>')
    async def session_diagnostics(request, session_id, kind):
        await _require_access(authorize, request, 'Diagnostic access denied')
        inspector = Inspector(app.ctx.agent, unquote(session_id, errors='strict'))
        if kind == 'state':
            return response.json(await inspector.state(request.args.get('source', 'stored')))
        if kind == 'requests':
            try:
                return response.json(await inspector.model_debug(request.args.get('request_id'),
                                     event_sequence=cursor(request, 'event_sequence')))
            except ModelDiagnosticsUnavailable:
                return response.json({'error': 'model_diagnostics_unavailable'}, status=404)
        return response.json({'error': 'not_found'}, status=404)
