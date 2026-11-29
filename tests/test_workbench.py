import asyncio
import json
from types import SimpleNamespace

import pytest
import yaml

from cota.debug.inspector import Inspector
from cota.debug.server import WorkbenchServer, serve_stored
from cota.dst import DST
from cota.events import BotUtterEvent, Event, UserUtterEvent
from cota.store import MemoryStore, SQLStore
from cota.workbench import dialogue_page, open_bot_store
from tests.test_debug_viewer import request_debug


@pytest.fixture(params=['memory', 'sqlite'])
def store(request, tmp_path):
    value = MemoryStore() if request.param == 'memory' else SQLStore(db=str(tmp_path / 'sessions.db'))
    yield value
    if hasattr(value, 'engine'):
        value.engine.dispose()


async def conversation(store, sid):
    dst = DST(sid, None)
    first, second = UserUtterEvent('long ' * 201), UserUtterEvent('second')
    dst.append_event(first)
    dst.append_event(second)
    for run, user in [('one', first), ('two', second)]:
        dst.append_event(Event('run_started', {'input_event_id': user.event_id}, run_id=run))
        dst.append_event(BotUtterEvent('answer ' + run, run_id=run))
        dst.append_event(Event('run_finished', {'status': 'completed'}, run_id=run))
    await store.save(dst)


@pytest.mark.asyncio
async def test_workbench_without_capture_reads_conversation_and_exports_causal_turns(store, monkeypatch):
    await conversation(store, 's')
    before = await store.session_metadata('s')
    def forbidden(*a, **kw):
        pytest.fail('Working with dialogue must not read diagnostics or reconstruct DST')
    for name in ('model_debug', 'load', '_read'):
        monkeypatch.setattr(store, name, forbidden)
    viewer = WorkbenchServer(Inspector(SimpleNamespace(store=store, name='bot', workspace_path='/tmp')))
    root = '/' + viewer.token + '/api/'
    page = json.loads((await request_debug(viewer, root + 'dialogue?session_id=s&limit=2')).text)
    assert [r['run_id'] for r in page['messages']] == ['one', 'two'] and page['has_more']
    earlier = await dialogue_page(store, 's', before=page['messages'][0]['sequence'], limit=2)
    assert earlier['messages'][0]['text'] == 'long ' * 201
    assert not earlier['has_more'] and 'payload' not in earlier['messages'][0]
    newer = await dialogue_page(store, 's', after=page['messages'][0]['sequence'])
    assert [m['run_id'] for m in newer['messages']] == ['two']
    async def export(query):
        return await request_debug(viewer, root + 'annotation?session_id=s' + query)
    file = await export('&run_id=one')
    assert file.status == 200
    assert yaml.safe_load(file.text)['policies'][0]['steps'] == [
        {'user': 'long ' * 201}, {'bot': [{'reply': 'answer one'}]}]
    assert json.loads(file.text.splitlines()[0].removeprefix('# Cota Trace: ')) == {
        'session_id': 's', 'through_sequence': 8, 'run_ids': ['one']}
    ordered = yaml.safe_load((await export('&run_id=two&run_id=one')).text)['policies'][0]['steps']
    assert [step['user'] for step in ordered if 'user' in step] == ['long ' * 201, 'second']
    assert (await export('&run_id=')).status == 400
    assert (await export('&run_id=one&run_id=one')).status == 400
    assert (await export('&run_id=unknown')).status == 404
    assert (await request_debug(viewer, root + 'annotation?session_id=unknown&run_id=one')).status == 404
    assert (await request_debug(viewer, root + 'dialogue?session_id=s&before=2&after=1')).status == 400
    trace = json.loads((await request_debug(viewer, root + 'events?session_id=s&run_id=two')).text)
    assert {e['run_id'] for e in trace['events']} == {'two'}
    assert await store.session_metadata('s') == before


@pytest.mark.asyncio
async def test_standalone_reader_never_boots_agent_or_creates_missing_schema(tmp_path, monkeypatch, capsys):
    import sqlalchemy as sa
    from cota.agent import Agent
    (tmp_path / 'agent.yml').write_text('system: {name: test}')
    (tmp_path / 'endpoints.yml').write_text('base_store: {type: sql, dialect: sqlite, db: db.sqlite}')
    db = tmp_path / 'db.sqlite'
    with pytest.raises(ValueError, match='不存在'):
        open_bot_store(tmp_path)
    assert not db.exists()
    db.touch()
    with pytest.raises(ValueError, match='Missing Store table'):
        open_bot_store(tmp_path)
    assert db.stat().st_size == 0
    writer = SQLStore(db=str(db))
    await conversation(writer, 's')
    writer.engine.dispose()
    def forbidden(*args, **kwargs):
        pytest.fail('Standalone viewing must not initialize the Bot or create tables')
    monkeypatch.setattr(Agent, 'load_from_path', forbidden)
    monkeypatch.setattr(sa.MetaData, 'create_all', forbidden)
    ready = asyncio.Event()
    original = WorkbenchServer.start
    async def start(viewer):
        url = await original(viewer)
        ready.set()
        return url
    monkeypatch.setattr(WorkbenchServer, 'start', start)
    task = asyncio.create_task(serve_stored(tmp_path, 's'))
    try:
        await asyncio.wait_for(ready.wait(), timeout=3)
        url = capsys.readouterr().out.strip().removeprefix('Cota 工作台：')
        assert url.endswith('/?session_id=s')
        from aiohttp import ClientSession
        async with ClientSession() as client:
            async with client.get(url) as response:
                assert 'Cota 工作台' in await response.text()
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
