"""Management reads are opt-in and authorized by the embedding application."""
from functools import partial

import pytest

from cota.dst import DST
from cota.events import UserUtterEvent, BotUtterEvent, Event
from cota.server import create_app
from tests.test_web_app_integration import running_app


async def unused_model(**kwargs):
    raise AssertionError('Management reads must not execute the model')


@pytest.mark.asyncio
async def test_default_chat_service_does_not_mount_management_reads(tmp_path):
    async with running_app(tmp_path, unused_model) as server:
        for path in ('/api/sessions', '/api/sessions/other/events', '/api/sessions/other/runs/run/trace'):
            async with server.http.get(server.url + path) as response:
                assert response.status == 404


@pytest.mark.asyncio
async def test_management_routes_preserve_rest_reads_behind_application_authorization(tmp_path):
    checked = []

    async def authorize(request):
        checked.append(request.path)
        return request.headers.get('Authorization') == 'Bearer management-access'

    factory = partial(create_app, session_api_authorize=authorize)
    async with running_app(tmp_path, unused_model, app_factory=factory) as server:
        dst = DST('internal-session', server.agent)
        dst.append_event(UserUtterEvent('hello'))
        dst.append_event(Event('run_started', {'input_event_id': dst.latest_user_event.event_id}, run_id='run1'))
        dst.append_event(BotUtterEvent('saved reply'))
        dst.append_event(Event('run_finished', {'status': 'completed'}))
        await server.store.save(dst)
        paths = ('/api/sessions', '/api/sessions?order=recent', '/api/sessions/internal-session',
                 '/api/sessions/internal-session/events', '/api/sessions/internal-session/events/1',
                 '/api/sessions/internal-session/history', '/api/sessions/internal-session/runs/run1/trace',
                 '/api/sessions/internal-session/export')
        for path in paths:
            async with server.http.get(server.url + path) as response:
                assert response.status == 403
                assert (await response.json())['error'] == 'unauthorized'
            async with server.http.get(server.url + path, headers={'Authorization': 'Bearer management-access'}) as response:
                assert response.status == 200, (path, await response.text())
                data = await response.json()
                assert data
                if path.endswith('?order=recent'):
                    assert data['sessions'][0]['preview'] == 'hello'
        async with server.http.get(server.url + '/api/sessions/internal-session/export?format=yaml',
                                   headers={'Authorization': 'Bearer management-access'}) as response:
            assert response.status == 200 and 'policies:' in await response.text()
        assert len(checked) == 2 * len(paths) + 1
        server.model.generate_chat.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize('decision', [None, 1])
async def test_management_requires_explicit_true_from_external_callback(tmp_path, decision):
    factory = partial(create_app, session_api_authorize=lambda request: decision)
    async with running_app(tmp_path, unused_model, app_factory=factory) as server:
        async with server.http.get(server.url + '/api/sessions') as response:
            assert response.status == 403

@pytest.mark.asyncio
async def test_workbench_api_scope_and_draft_parity(tmp_path):
    from cota.annotation_files import worksheet_text
    from cota.workbench import policy_draft
    from tests.test_annotation_worksheet import conversation
    management = lambda r: r.headers.get('X-Management') == 'yes'
    diagnostics = lambda r: r.headers.get('X-Diagnostics') == 'yes'
    factory = partial(create_app, session_api_authorize=management, diagnostics_api_authorize=diagnostics)
    async with running_app(tmp_path, unused_model, app_factory=factory) as server:
        await server.store.save(conversation())
        base = server.url + '/api/sessions/conversation'
        auth = {'X-Management': 'yes'}
        async with server.http.get(base + '/dialogue') as res:
            assert res.status == 403
        async with server.http.get(base + '/dialogue?limit=1', headers=auth) as res:
            msg, = (await res.json())['messages']
            assert msg['run_id'] == 'run-1' and msg['text'] == '北京今天晴。'
            assert 'payload' not in msg
        async with server.http.get(base + '/export?format=yaml&run_id=run-1', headers=auth) as res:
            assert await res.text() == worksheet_text(*await policy_draft(server.store, 'conversation', ['run-1']))
        for query, status in [('run_id=', 400), ('run_id=other', 404)]:
            async with server.http.get(base + '/export?' + query, headers=auth) as res:
                assert res.status == status
        for headers, status in [(auth, 403), ({'X-Diagnostics': 'yes'}, 403),
                                ({**auth, 'X-Diagnostics': 'yes'}, 200)]:
            async with server.http.get(base + '/diagnostics/requests', headers=headers) as res:
                assert res.status == status
        server.model.generate_chat.assert_not_awaited()

    async with running_app(tmp_path, unused_model, app_factory=partial(create_app, session_api_authorize=management)) as server:
        async with server.http.get(server.url + '/api/sessions/x/diagnostics/state', headers={'X-Management': 'yes'}) as res:
            assert res.status == 404
