"""Service debug reads persisted sessions without a live Shell/Processor."""
import json
from types import SimpleNamespace

import pytest

from cota.debug.inspector import Inspector
from cota.debug.server import DebugServer
from cota.dst import DST
from cota.events import UserUtterEvent, BotUtterEvent
from cota.store import MemoryStore, SQLStore
from tests.test_debug_viewer import request_debug


@pytest.fixture(params=['memory', 'sqlite'])
def store(request, tmp_path):
    value = MemoryStore() if request.param == 'memory' else SQLStore(db=str(tmp_path / 'service.db'))
    yield value
    if hasattr(value, 'engine'):
        value.engine.dispose()


@pytest.mark.asyncio
async def test_session_page_is_bounded_without_restoring_dst(store, monkeypatch):
    for name in ('partner:a', 'partner:b', 'web:c'):
        dst = DST(name, None)
        dst.append_event(UserUtterEvent(name))
        await store.save(dst)
    def forbidden(*args, **kwargs):
        raise AssertionError('Listing sessions must not reconstruct history')
    monkeypatch.setattr(store, 'load', forbidden)
    first = await store.session_page(limit=2)
    assert [r['session_id'] for r in first['sessions']] == ['partner:a', 'partner:b']
    assert first['has_more']
    second = await store.session_page(after=first['cursor'], limit=2)
    assert [r['session_id'] for r in second['sessions']] == ['web:c']
    assert not second['has_more']
    with pytest.raises(ValueError):
        await store.session_page(limit=100000)


@pytest.mark.asyncio
async def test_recent_picker_pages_by_activity_and_previews_only_first_user_message(store, monkeypatch):
    ticks = iter([2., 4., 1., 2.])
    monkeypatch.setattr('cota.store.base.time', SimpleNamespace(time=lambda: next(ticks)))
    file = {'id': 'f_' + '1' * 32, 'name': '分镜.pdf', 'size': 10, 'mime_type': 'application/pdf'}
    for sid, opening in [('b:two', UserUtterEvent('查天气' * 100)), ('z', UserUtterEvent('', attachments=[file])),
                         ('old', None), ('a', UserUtterEvent('再查一下'))]:
        dst = DST(sid, None)
        dst.append_event(BotUtterEvent('welcome'))
        if opening:
            dst.append_event(opening)
            dst.append_event(UserUtterEvent('later message'))
        await store.save(dst)
    def forbidden(*args, **kwargs):
        raise AssertionError('The picker must not fetch individual histories or restore DST')
    for name in ('load', '_query_events', 'event_headers'):
        monkeypatch.setattr(store, name, forbidden)
    page = await store.session_page(order='recent', limit=2)
    older = await store.session_page(order='recent', after=page['cursor'], limit=2)
    assert page['has_more'] and not older['has_more']
    assert [(r['session_id'], r['preview']) for r in page['sessions'] + older['sessions']] == [
        ('z', '分镜.pdf'), ('a', '再查一下'), ('b:two', '查天气' * 40), ('old', '')]
    for invalid in ('2:', 'nan:a', 'missing'):
        with pytest.raises(ValueError):
            await store.session_page(order='recent', after=invalid)


@pytest.mark.asyncio
async def test_service_viewer_selects_session_and_reads_delivery_without_mutation(store):
    dst = DST('partner:room', None)
    dst.append_event(UserUtterEvent('hello'))
    reply = BotUtterEvent('answer')
    dst.append_event(reply)
    await store.save(dst, delivery_target={'channel': 'partner', 'scope': 'app-one', 'chat_id': 'room'})
    inspector = Inspector(SimpleNamespace(name='test', store=store, workspace_path='/tmp'))
    viewer = DebugServer(inspector)
    prefix = '/' + viewer.token
    sessions = await request_debug(viewer, prefix + '/api/sessions?order=recent&limit=1')
    session = json.loads(sessions.text)['sessions'][0]
    assert session['session_id'] == 'partner:room' and session['preview'] == 'hello'
    events = await request_debug(viewer, prefix + '/api/events?session_id=partner%3Aroom')
    assert json.loads(events.text)['after_sequence'] == 2
    deliveries = await request_debug(viewer, prefix + '/api/deliveries?session_id=partner%3Aroom')
    row = json.loads(deliveries.text)['deliveries'][0]
    assert row['event_id'] == reply.event_id
    assert row['status'] == 'pending'
    assert row['attempts'] == 0
    assert inspector.session_id is None
    assert (await store.delivery(dst.session_id, reply.event_id))['attempts'] == 0
    state = await request_debug(viewer, prefix + '/api/state?session_id=partner%3Aroom&source=stored')
    assert json.loads(state.text)['available']
    assert (await request_debug(viewer, prefix + '/api/sessions?limit=100000')).status == 400

@pytest.mark.asyncio
async def test_workbench_without_debug_does_not_enable_capture_or_expose_management(tmp_path, monkeypatch):
    from functools import partial
    from cota.server import create_app
    from tests.test_web_app_integration import running_app
    from tests.test_session_api import unused_model

    monkeypatch.setenv('COTA_DEBUG_EMBED', '1')
    async with running_app(tmp_path, unused_model, app_factory=partial(create_app, workbench=True)) as server:
        viewer = server.app.ctx.debug_viewer
        assert viewer is not None and not server.store.debug_enabled
        async with server.http.get(viewer.origin + '/' + viewer.token + '/api/sessions') as response:
            assert response.status == 200
        for path in ('/api/sessions', '/debug/' + viewer.token + '/'):
            async with server.http.get(server.url + path) as response:
                assert response.status == 404
    assert viewer.runner is None
