import asyncio
import sqlite3
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from cota.executor.scheduler import SchedulerService, backend


CTX = {'owner': 'alice', 'origin_session': 'room/7', 'route': {'channel': 'im', 'scope': 'app', 'chat_id': '7'}}
EVERY = {'type': 'every', 'every_seconds': 60}


def create(service, schedule=None, **kwargs):
    return service.manage('create', **CTX, name='Reminder', text='Check tickets',
                          schedule=schedule or EVERY, **kwargs)


def manage(service, action, job_id=None, **fields):
    return service.manage(action, **CTX, job_id=job_id, **fields)


async def eventually(check):
    async with asyncio.timeout(2):
        while not check():
            await asyncio.sleep(.005)


async def test_relative_deadline_uses_scheduler_clock_once_and_survives_restart(tmp_path, monkeypatch):
    current = datetime(2035, 1, 1, tzinfo=timezone.utc).timestamp()
    monkeypatch.setattr(backend, 'now', lambda: current)
    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', AsyncMock())
    await service.start()
    try:
        job = create(service, {'type': 'at', 'at': '+5m'})
        assert job['next_run_at'] == current + 300
        assert job['schedule']['at'] == '2035-01-01T00:05:00+00:00'
        await service.stop()
        current += 60
        await service.start()
        assert manage(service, 'list')['jobs'][0]['next_run_at'] == current + 240
    finally:
        await service.stop()


async def test_management_is_durable_and_scoped_to_owner_and_origin(tmp_path):
    path = tmp_path / '.cota' / 'schedules.sqlite3'
    service = backend.BotScheduler(path, AsyncMock())
    await service.start()
    try:
        job = create(service)
        for overrides in [{'owner': 'bob'}, {'origin_session': 'room/8'}]:
            ctx = {**CTX, **overrides}
            assert service.manage('list', **ctx)['jobs'] == []
            for action in ['update', 'pause', 'resume', 'cancel', 'history']:
                with pytest.raises(ValueError, match='not found'):
                    service.manage(action, **ctx, job_id=job['id'])
        assert manage(service, 'pause', job['id'])['status'] == 'paused'
        with pytest.raises(ValueError):
            manage(service, 'update', job['id'], name='lost update', schedule={'type': 'every', 'every_seconds': 0})
        assert manage(service, 'list')['jobs'][0]['name'] == 'Reminder'
        assert manage(service, 'update', job['id'], text='Updated', notify=True)['notify']
    finally:
        await service.stop()

    restarted = backend.BotScheduler(path, AsyncMock())
    await restarted.start()
    try:
        stored = manage(restarted, 'list')['jobs'][0]
        assert (stored['id'], stored['text'], stored['status']) == (job['id'], 'Updated', 'paused')
        assert manage(restarted, 'resume', job['id'])['status'] == 'active'
        assert manage(restarted, 'cancel', job['id'])['status'] == 'cancelled'
        assert manage(restarted, 'list')['jobs'] == []
        assert manage(restarted, 'history', job['id'])['occurrences'] == []
        with pytest.raises(ValueError, match='route'):
            restarted.manage('create', **{**CTX, 'route': None}, text='hello', name='hi', schedule=EVERY, notify=True)
    finally:
        await restarted.stop()


async def test_empty_scheduler_sleeps_and_new_earliest_deadline_wakes_it(tmp_path, monkeypatch):
    called = asyncio.Event()

    async def dispatch(job, occurrence):
        called.set()
        return {'status': 'completed', 'run_id': 'r1', 'delivery': 'disabled'}

    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', dispatch)
    monkeypatch.setattr(service, 'CLOCK_RECHECK', .015)
    await service.start()
    try:
        await asyncio.sleep(0)
        queries = []
        service._db.set_trace_callback(queries.append)
        await asyncio.sleep(.06)
        assert not queries
        create(service, {'type': 'at', 'at': '+1d'})
        await asyncio.sleep(0)
        short = create(service, {'type': 'at', 'at': '+0.05s'})
        await asyncio.wait_for(called.wait(), .5)
        history = manage(service, 'history', short['id'])['occurrences']
        assert [(v['status'], v['run_id'], v['delivery']) for v in history] == [('completed', 'r1', 'disabled')]
    finally:
        await service.stop()


async def test_exclusive_leadership_includes_application_drain(tmp_path):
    path = tmp_path / 'jobs.sqlite'
    first, second = [backend.BotScheduler(path, AsyncMock()) for _ in range(2)]
    await first.start()

    async def drain():
        with pytest.raises(RuntimeError, match='scheduler|Scheduler'):
            await second.start()

    try:
        await drain()
        await first.stop(before_release=drain)
        await second.start()
    finally:
        await first.stop()
        await second.stop()


@pytest.mark.parametrize('schedule,latest', [
    ({'type': 'every', 'every_seconds': 120}, '2027-01-04T01:02:00+00:00'),
    ({'type': 'cron', 'expr': '0 9 * * *', 'tz': 'Asia/Shanghai'}, '2027-01-04T01:00:00+00:00'),
])
async def test_downtime_coalesces_to_latest_actual_slot(tmp_path, monkeypatch, schedule, latest):
    path = tmp_path / 'jobs.sqlite'
    initial = datetime(2027, 1, 1, tzinfo=timezone.utc).timestamp()
    simulated = [initial]
    monkeypatch.setattr(backend, 'now', lambda: simulated[0])
    seen = []

    async def dispatch(job, occurrence):
        seen.append((job, occurrence))
        return {'status': 'completed'}

    service = backend.BotScheduler(path, dispatch)
    await service.start()
    job = create(service, schedule, notify=True)
    await service.stop()
    simulated[0] = datetime(2027, 1, 4, 1, 2, 46, tzinfo=timezone.utc).timestamp()
    await service.start()
    try:
        await eventually(lambda: seen)
        received, occurrence = seen[0]
        assert received['id'] == job['id'] and received['route'] == CTX['route']
        assert occurrence['scheduled_at'] == datetime.fromisoformat(latest).timestamp()
        assert occurrence['session_id'] == 'schedule:' + occurrence['id']
        assert manage(service, 'list')['jobs'][0]['next_run_at'] > simulated[0]
        assert len(manage(service, 'history')['occurrences']) == 1
    finally:
        await service.stop()


async def test_recovery_reconciles_original_identity_and_prompt_then_stops(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, 'MIN_INTERVAL', .01)
    path = tmp_path / 'jobs.sqlite'
    seen = []

    async def first_dispatch(job, occurrence):
        seen.append((job, occurrence))
        await asyncio.Event().wait()

    first = backend.BotScheduler(path, first_dispatch)
    await first.start()
    job = create(first, {'type': 'every', 'every_seconds': .03})
    await eventually(lambda: seen)
    # Change the job while its first occurrence owns a durable snapshot.
    first.manage('update', **{**CTX, 'route': {'channel': 'different'}}, job_id=job['id'],
                 text='changed', notify=True, schedule=EVERY)
    await first.stop()

    async def recover(job, occurrence):
        seen.append((job, occurrence))
        return {'status': 'interrupted', 'run_id': 'started-before-restart'}

    second = backend.BotScheduler(path, recover)
    await second.start()
    try:
        await eventually(lambda: len(seen) == 2)
        assert [v[0]['text'] for v in seen] == ['Check tickets', 'Check tickets']
        assert [v[0]['route'] for v in seen] == [None, None]
        a, b = (v[1] for v in seen)
        assert not a['recovering'] and b['recovering']
        assert (a['id'], a['session_id'], a['scheduled_at']) == (b['id'], b['session_id'], b['scheduled_at'])
        assert manage(second, 'history', job['id'])['occurrences'][0]['status'] == 'interrupted'
        await second.stop()
        await second.start()
        await asyncio.sleep(.04)
        assert len(seen) == 2
    finally:
        await second.stop()


async def test_known_admission_retries_keep_identity_and_ambiguous_exception_is_terminal(tmp_path):
    seen = []

    async def dispatch(job, occurrence):
        seen.append(occurrence)
        if len(seen) == 1:
            raise backend.AdmissionRetry('temporarily full')
        raise OSError('failed after admission')

    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', dispatch)
    service.RETRY_DELAY = .01
    await service.start()
    try:
        job = create(service, {'type': 'at', 'at': '+0.03s'})
        await eventually(lambda: len(seen) == 2)
        assert seen[0]['id'] == seen[1]['id'] and not any(v['recovering'] for v in seen)
        assert manage(service, 'history', job['id'])['occurrences'][0]['status'] == 'failed'
        await asyncio.sleep(.04)
        assert len(seen) == 2
    finally:
        await service.stop()


async def test_capacity_limits_claims_and_never_overlaps_job(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, 'MIN_INTERVAL', .01)
    busy, started = set(), []
    release = asyncio.Event()

    async def dispatch(job, occurrence):
        assert job['id'] not in busy
        busy.add(job['id'])
        started.append(job['id'])
        await release.wait()
        busy.remove(job['id'])
        return {'status': 'completed'}

    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', dispatch, max_concurrent_callbacks=2)
    await service.start()
    try:
        for _ in range(4):
            create(service, {'type': 'every', 'every_seconds': .02})
        await eventually(lambda: len(started) == 2)
        await asyncio.sleep(.07)
        assert len(manage(service, 'history')['occurrences']) == 2
        release.set()
        await eventually(lambda: len(set(started)) == 4)
        assert all(v['status'] != 'failed' for v in manage(service, 'history')['occurrences'])
    finally:
        await service.stop()


async def test_failed_occurrence_insert_does_not_advance_job_or_dispatch(tmp_path):
    path = tmp_path / 'jobs.sqlite'
    dispatch = AsyncMock(return_value={'status': 'completed'})
    service = backend.BotScheduler(path, dispatch)
    await service.start()
    try:
        with sqlite3.connect(path) as db:
            db.execute("CREATE TRIGGER blocked BEFORE INSERT ON occurrences BEGIN SELECT RAISE(FAIL,'disk full'); END")
        job = create(service, {'type': 'at', 'at': '+0.03s'})
        await asyncio.sleep(.09)
        assert manage(service, 'list')['jobs'][0]['next_run_at'] == job['next_run_at']
        assert not manage(service, 'history')['occurrences'] and not dispatch.called
        with sqlite3.connect(path) as db:
            db.execute('DROP TRIGGER blocked')
        await service.stop()
        await service.start()
        await eventually(lambda: dispatch.called)
    finally:
        await service.stop()


async def test_legacy_idle_waits_for_mutation_and_fires_short_deadline(tmp_path):
    service = SchedulerService(str(tmp_path / 'jobs.json'))
    service.TICK_INTERVAL = .015
    called = asyncio.Event()

    async def callback(job):
        called.set()

    service.set_callback(callback)
    tick = service._tick = AsyncMock(wraps=service._tick)
    await service.start()
    try:
        await asyncio.sleep(.065)
        assert tick.await_count == 1
        await service.add_job('soon', {'type': 'at', 'at': '+.03s'}, {})
        await asyncio.wait_for(called.wait(), .25)
    finally:
        await service.stop()


async def test_disk_failure_after_work_finishes_retries_the_receipt_only(tmp_path):
    path = tmp_path / 'jobs.sqlite'
    seen = []

    async def callback(job, occurrence):
        seen.append(occurrence['id'])
        return {'status': 'completed', 'run_id': 'run1'}

    service = backend.BotScheduler(path, callback)
    service.RETRY_DELAY = .02
    await service.start()
    try:
        with sqlite3.connect(path) as db:
            db.execute("""CREATE TRIGGER blocked BEFORE UPDATE OF outcome ON occurrences
                          BEGIN SELECT RAISE(FAIL,'disk full'); END""")
        job = create(service, {'type': 'at', 'at': '+.02s'})
        await eventually(lambda: seen)
        await asyncio.sleep(.04)
        with sqlite3.connect(path) as db:
            db.execute('DROP TRIGGER blocked')
        await eventually(lambda: manage(service, 'history', job['id'])['occurrences'][0]['status'] == 'completed')
        assert len(seen) == 1
    finally:
        await service.stop()


async def test_cancelled_stop_waiter_cannot_release_leadership_early(tmp_path):
    path = tmp_path / 'jobs.sqlite'
    first, second = [backend.BotScheduler(path, AsyncMock()) for _ in range(2)]
    draining, drained = asyncio.Event(), asyncio.Event()

    async def drain():
        draining.set()
        await drained.wait()

    await first.start()
    waiter = asyncio.create_task(first.stop(before_release=drain))
    await draining.wait()
    try:
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        with pytest.raises(RuntimeError, match='cheduler'):
            await second.start()
        drained.set()
        await first.stop()
        await second.start()
    finally:
        drained.set()
        await first.stop()
        await second.stop()


@pytest.mark.parametrize('expr', ['R R * * *', '* * * * * *', '0 0 1 1 * 0 2030'])
async def test_standard_cron_has_a_reproducible_calendar(tmp_path, expr):
    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', AsyncMock())
    await service.start()
    try:
        with pytest.raises(ValueError, match='cron'):
            create(service, {'type': 'cron', 'expr': expr})
    finally:
        await service.stop()


async def test_failed_drain_holds_lock_until_a_successful_retry(tmp_path):
    path = tmp_path / 'jobs.sqlite'
    service, contender = [backend.BotScheduler(path, AsyncMock()) for _ in range(2)]
    drain = AsyncMock(side_effect=[RuntimeError('executor still live'), None])
    await service.start()
    try:
        with pytest.raises(RuntimeError, match='still live'):
            await service.stop(before_release=drain)
        with pytest.raises(RuntimeError, match='cheduler'):
            await contender.start()
        await service.stop()
        assert drain.await_count == 2
        await contender.start()
    finally:
        await service.stop()
        await contender.stop()


async def test_limits_follow_owner_across_rooms_and_release_on_cancel(tmp_path):
    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', AsyncMock())
    await service.start()
    try:
        jobs = [create(service) for _ in range(32)]
        other_room = {**CTX, 'origin_session': 'different'}
        other_owner = {**CTX, 'owner': 'bob'}
        args = {'text': 'Follow up', 'name': 'Check', 'schedule': EVERY}
        manage(service, 'pause', jobs[0]['id'])
        with pytest.raises(ValueError, match='32'):
            service.manage('create', **other_room, **args)
        assert service.manage('create', **other_owner, **args)['status'] == 'active'
        manage(service, 'cancel', jobs[0]['id'])
        assert service.manage('create', **other_room, **args)['status'] == 'active'
    finally:
        await service.stop()


async def test_minimum_interval_enforced_on_create_and_update(tmp_path):
    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', AsyncMock())
    too_frequent = {'type': 'every', 'every_seconds': 59.999}
    await service.start()
    try:
        with pytest.raises(ValueError, match='60'):
            create(service, too_frequent)
        job = create(service)
        with pytest.raises(ValueError, match='60'):
            manage(service, 'update', job['id'], schedule=too_frequent)
        assert manage(service, 'list')['jobs'][0]['schedule'] == EVERY
    finally:
        await service.stop()


async def test_legacy_completion_cannot_release_next_callback_reservation(tmp_path):
    service = SchedulerService(str(tmp_path / 'jobs.json'))
    started = asyncio.Event()
    first = True

    async def callback(job):
        nonlocal first
        if first:
            first = False
            # A caller queued on the same event loop can start the next run
            # before the old task's completion callbacks have been serviced.
            asyncio.create_task(service.trigger_job(job.id))
        else:
            started.set()
            await asyncio.Event().wait()

    service.set_callback(callback)
    job = await service.add_job('legacy', EVERY, {})
    try:
        await service.trigger_job(job.id)
        await asyncio.wait_for(started.wait(), .3)
        assert not await service.trigger_job(job.id)
    finally:
        await service.stop()


async def test_unfinished_one_shot_counts_towards_owner_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(backend, 'MAX_OWNER_JOBS', 1)
    started, release = asyncio.Event(), asyncio.Event()

    async def dispatch(job, occurrence):
        started.set()
        await release.wait()
        return {'status': 'completed'}

    service = backend.BotScheduler(tmp_path / 'jobs.sqlite', dispatch)
    await service.start()
    try:
        job = create(service, {'type': 'at', 'at': '+.02s'})
        await asyncio.wait_for(started.wait(), .4)
        with pytest.raises(ValueError, match='per owner'):
            create(service)
        release.set()
        await eventually(lambda: manage(service, 'history', job['id'])['occurrences'][0]['status'] == 'completed')
        assert manage(service, 'list')['jobs'] == []
        assert create(service)['status'] == 'active'
    finally:
        await service.stop()


async def test_external_sqlite_writer_does_not_block_chat_event_loop(tmp_path):
    from time import monotonic
    path = tmp_path / 'schedules.sqlite3'
    service = backend.BotScheduler(path, AsyncMock())
    await service.start()
    blocker = sqlite3.connect(path)
    try:
        blocker.execute('BEGIN IMMEDIATE')
        started = monotonic()
        with pytest.raises(sqlite3.OperationalError, match='locked'):
            create(service)
        assert monotonic() - started < .5
    finally:
        blocker.close()
        await service.stop()


async def test_owner_acquires_lock_but_leaves_due_jobs_unclaimed_until_app_is_ready(tmp_path):
    ready = asyncio.Event()
    dispatch = AsyncMock(return_value={'status': 'completed'})
    service = backend.BotScheduler(tmp_path / 'jobs.db', dispatch)
    await service.start(ready=ready)
    try:
        job = create(service, {'type': 'at', 'at': '+0.02s'})
        await asyncio.sleep(.05)
        assert not manage(service, 'history', job['id'])['occurrences']
        ready.set()
        await eventually(lambda: dispatch.await_count == 1)
    finally:
        await service.stop()
