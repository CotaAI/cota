"""Local durable scheduler for Application. All methods run on its event loop."""

import asyncio
import json
import logging
import math
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from time import time as now
from uuid import uuid4
from zoneinfo import ZoneInfo

from croniter import croniter

from .service import _compute_next_run, _validated_schedule
from .types import ScheduleConfig

logger = logging.getLogger(__name__)


class AdmissionRetry(Exception):
    """The host can positively identify a transient failure to admit work."""


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY, owner TEXT NOT NULL, origin_session TEXT NOT NULL,
    name TEXT NOT NULL, text TEXT NOT NULL, schedule TEXT NOT NULL, route TEXT,
    notify INTEGER NOT NULL, status TEXT NOT NULL, next_run_at REAL, created_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS jobs_due ON jobs(next_run_at) WHERE status='active';
CREATE INDEX IF NOT EXISTS jobs_owner ON jobs(owner,origin_session,created_at);
CREATE TABLE IF NOT EXISTS occurrences (
    id TEXT PRIMARY KEY, job_id TEXT NOT NULL REFERENCES jobs(id), scheduled_at REAL NOT NULL,
    snapshot TEXT NOT NULL, state TEXT NOT NULL, retry_at REAL NOT NULL DEFAULT 0,
    attempts INTEGER NOT NULL DEFAULT 0, outcome TEXT, finished_at REAL,
    UNIQUE(job_id,scheduled_at)
);
CREATE UNIQUE INDEX IF NOT EXISTS unfinished_job ON occurrences(job_id) WHERE state!='finished';
CREATE INDEX IF NOT EXISTS pending_due ON occurrences(retry_at) WHERE state!='finished';
"""
_ELIGIBLE_JOBS = """ FROM jobs j WHERE status='active' AND next_run_at IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM occurrences o WHERE o.job_id=j.id AND o.state!='finished')"""
_SCHEDULE_FIELDS = {'at': {'at', 'tz'}, 'every': {'every_seconds'}, 'cron': {'expr', 'tz'}}
_FIELDS = {'name', 'text', 'schedule', 'notify'}
MIN_INTERVAL = 60
MAX_OWNER_JOBS = 32


def _string(value, key, limit):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError(f'{key} must be a nonempty string of at most {limit} characters')
    return value


def _schedule(data):
    if not isinstance(data, dict) or not isinstance(data.get('type'), str) or data['type'] not in _SCHEDULE_FIELDS:
        raise ValueError('schedule requires a type of at, every, or cron')
    if data.keys() - {'type'} - _SCHEDULE_FIELDS[data['type']]:
        raise ValueError('Unexpected schedule field')
    if data['type'] == 'at':
        _string(data.get('at'), 'at', 255)
    if data['type'] == 'cron':
        fields = _string(data.get('expr'), 'expr', 255).lower().split()
        if len(fields) != 5 or any(field.startswith(('r', 'h')) for field in fields):
            raise ValueError('Expected a deterministic five-field cron expression')
    if 'tz' in data:
        _string(data['tz'], 'tz', 255)
    try:
        sched = _validated_schedule(data)
        if sched.type == 'every' and sched.every_seconds < MIN_INTERVAL:
            raise ValueError(f'every_seconds must be at least {MIN_INTERVAL}')
        current = now()
        first = _compute_next_run(sched, current)
    except (OverflowError, OSError) as exc:
        raise ValueError('Schedule time is outside the supported range') from exc
    if first is None or not math.isfinite(first) or first <= current:
        raise ValueError('Schedule must have a future occurrence')
    return sched.to_dict(), first


def _slots(data, due, current):
    """Latest eligible slot and next deadline, preserving interval/calendar phase."""
    schedule = ScheduleConfig.from_dict(data)
    if schedule.type == 'at':
        return due, None
    if schedule.type == 'every':
        interval = schedule.every_seconds
        latest = due + math.floor((current - due) / interval) * interval
        return latest, latest + interval
    tz = ZoneInfo(schedule.tz) if schedule.tz else timezone.utc
    future = _compute_next_run(schedule, current)
    # Start the reverse iterator at the next boundary so an exact current
    # boundary is included (get_prev is exclusive).
    base = datetime.fromtimestamp(future, tz)
    latest = croniter(schedule.expr, base).get_prev(datetime).timestamp()
    return max(due, latest), future


def _job(row, *, private=False):
    result = {k: row[k] for k in ('id', 'name', 'text', 'status', 'next_run_at', 'created_at')}
    result.update(schedule=json.loads(row['schedule']), notify=bool(row['notify']))
    if private:
        result.update(owner=row['owner'], origin_session=row['origin_session'],
                      route=json.loads(row['route']) if row['notify'] and row['route'] else None)
    return result


def _identity(row):
    return {'id': row['id'], 'session_id': 'schedule:' + row['id'], 'scheduled_at': row['scheduled_at']}


class BotScheduler:
    """One bot, one local scheduler leader, bounded asynchronous dispatch.

    An unfinished occurrence keeps the input and delivery route frozen. On
    recovery dispatch receives recovering=True and must reconcile the existing
    Application receipt before attempting any work. A returned receipt is
    final. Only a positively identified admission failure is retried.
    """

    CLOCK_RECHECK = 60.
    RETRY_DELAY = 1.

    def __init__(self, path, dispatch, *, max_concurrent_callbacks=5):
        if type(max_concurrent_callbacks) is not int or max_concurrent_callbacks < 1:
            raise ValueError('max_concurrent_callbacks must be a positive integer')
        self.path = Path(path).resolve()
        self.dispatch = dispatch
        self._capacity = max_concurrent_callbacks
        self._db = self._leader = self._task = None
        self._active = {}
        self._wake = asyncio.Event()
        self._stopping = False
        self._stop_task = self._drain = None

    async def start(self, *, ready=None):
        if self._stopping:
            raise RuntimeError('Scheduler is stopping')
        if self._task is not None:
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        # Separate DB lets us hold a connection-scoped OS lock for the entire
        # leadership term while committing normal transactions in the job DB.
        leader = sqlite3.connect(str(self.path) + '.leader', timeout=0)
        try:
            leader.execute('BEGIN EXCLUSIVE')
        except sqlite3.OperationalError as exc:
            leader.close()
            if exc.sqlite_errorcode == sqlite3.SQLITE_BUSY:
                raise RuntimeError('Scheduler already running for this bot') from exc
            raise
        try:
            # SQLite lock waiting is synchronous; the timer already backs off asynchronously.
            self._db = sqlite3.connect(self.path, timeout=0)
            self._db.row_factory = sqlite3.Row
            self._db.execute('PRAGMA foreign_keys=ON')
            self._db.executescript(_SCHEMA)
            self._wake = asyncio.Event()
            self._task = asyncio.create_task(self._run(ready), name='cota-bot-scheduler')
            self._leader = leader
        except BaseException:
            if self._db is not None:
                self._db.close()
                self._db = None
            leader.close()
            raise

    async def stop(self, *, before_release=None):
        if self._stop_task is None:
            self._stopping = True
            if before_release is not None:
                self._drain = before_release
            self._stop_task = asyncio.create_task(self._stop())
        # The lock belongs to the drain operation, independent of its waiter.
        await asyncio.shield(self._stop_task)

    async def _stop(self):
        try:
            if self._task is not None:
                self._task.cancel()
                await asyncio.gather(self._task, return_exceptions=True)
                tasks = list(self._active.values())
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
            if self._drain is not None:
                # A failed drain keeps leadership until a later stop succeeds.
                await self._drain()
                self._drain = None
            self._active.clear()
            self._task = None
            if self._db is not None:
                self._db.close()
                self._db = None
            if self._leader is not None:
                self._leader.close()
                self._leader = None
            self._stopping = False
        finally:
            self._stop_task = None

    def manage(self, action, *, owner, origin_session, route=None, job_id=None, **fields):
        _string(owner, 'owner', 255)
        _string(origin_session, 'origin_session', 255)
        if self._db is None or self._stopping:
            raise RuntimeError('Scheduler is not running')
        if action not in ('create', 'list', 'update', 'pause', 'resume', 'cancel', 'history'):
            raise ValueError('Unknown schedule action')
        if fields.keys() - _FIELDS or (fields and action not in ('create', 'update')):
            raise ValueError('Unexpected schedule management field')
        if job_id is not None:
            _string(job_id, 'job_id', 255)
        if action in ('create', 'list') and job_id is not None:
            raise ValueError(f'{action} does not take job_id')
        db = self._db
        scope = (owner, origin_session)
        with db:
            if action == 'list':
                rows = db.execute("""SELECT * FROM jobs WHERE owner=? AND origin_session=?
                    AND status IN ('active','paused') ORDER BY created_at,id""", scope)
                return {'jobs': [_job(row) for row in rows]}
            row = None
            if job_id is not None or action not in ('create', 'history'):
                row = db.execute('SELECT * FROM jobs WHERE id=? AND owner=? AND origin_session=?',
                                 (job_id, *scope)).fetchone()
                if row is None:
                    raise ValueError('Schedule not found')
            if action == 'history':
                return {'occurrences': self._history(scope, job_id)}
            if action == 'create':
                count = db.execute("""SELECT COUNT(*) FROM jobs WHERE owner=?
                    AND status IN ('active','paused')""", (owner,)).fetchone()[0]
                if count >= MAX_OWNER_JOBS:
                    raise ValueError(f'At most {MAX_OWNER_JOBS} active or paused schedules per owner')
                schedule, deadline = _schedule(fields.get('schedule'))
                name = _string(fields.get('name'), 'name', 255)
                text = _string(fields.get('text'), 'text', 32768)
                notify = self._notify(fields.get('notify', False), route)
                job_id = uuid4().hex
                db.execute("""INSERT INTO jobs(id,owner,origin_session,name,text,schedule,route,notify,
                    status,next_run_at,created_at) VALUES(?,?,?,?,?,?,?,?,'active',?,?)""",
                    (job_id, *scope, name, text, json.dumps(schedule), json.dumps(route) if route else None,
                     notify, deadline, now()))
            else:
                self._change(row, action, fields)
            result = db.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        self._wake.set()
        return _job(result)

    @staticmethod
    def _notify(notify, route):
        if type(notify) is not bool:
            raise ValueError('notify must be a boolean')
        if notify and not route:
            raise ValueError('notify requires a trusted creator route')
        return notify

    def _change(self, row, action, fields):
        status, deadline = row['status'], row['next_run_at']
        if action == 'cancel':
            status, deadline = 'cancelled', None
        elif status not in ('active', 'paused'):
            raise ValueError('Schedule is no longer active')
        elif action == 'pause':
            status, deadline = 'paused', None
        elif action == 'resume' and status == 'paused':
            _, deadline = _schedule(json.loads(row['schedule']))
            status = 'active'
        elif action == 'update':
            schedule = row['schedule']
            if 'schedule' in fields:
                value, first = _schedule(fields['schedule'])
                schedule = json.dumps(value)
                deadline = first if status == 'active' else None
            name = _string(fields.get('name', row['name']), 'name', 255)
            text = _string(fields.get('text', row['text']), 'text', 32768)
            notify = self._notify(fields.get('notify', bool(row['notify'])), row['route'])
            self._db.execute('UPDATE jobs SET name=?,text=?,schedule=?,notify=? WHERE id=?',
                             (name, text, schedule, notify, row['id']))
        self._db.execute('UPDATE jobs SET status=?,next_run_at=? WHERE id=?', (status, deadline, row['id']))
        if action in ('pause', 'cancel'):
            self._db.execute("""UPDATE occurrences SET state='finished', outcome=?, finished_at=?
                WHERE job_id=? AND state='ready'""", (json.dumps({'status': 'cancelled'}), now(), row['id']))

    def _history(self, scope, job_id):
        sql = """SELECT o.* FROM occurrences o JOIN jobs j ON o.job_id=j.id
                 WHERE j.owner=? AND j.origin_session=?"""
        args = scope
        if job_id is not None:
            sql += ' AND j.id=?'
            args = (*scope, job_id)
        sql += ' ORDER BY o.scheduled_at DESC,o.id LIMIT 100'
        return [{**_identity(row), 'job_id': row['job_id'], 'attempts': row['attempts'],
                 'finished_at': row['finished_at'],
                 **(json.loads(row['outcome']) if row['outcome'] else {'status': row['state']})}
                for row in self._db.execute(sql, args)]

    def _claim(self, job, current):
        frozen = _job(job, private=True)
        slot, deadline = _slots(frozen['schedule'], job['next_run_at'], current)
        with self._db:
            # A backwards wall clock or an edit can revisit an existing slot.
            # Keep its original receipt and still advance the cursor.
            inserted = self._db.execute("""INSERT INTO occurrences(id,job_id,scheduled_at,snapshot,state)
                VALUES(?,?,?,?,'ready') ON CONFLICT(job_id,scheduled_at) DO NOTHING""",
                (uuid4().hex, job['id'], slot, json.dumps(frozen))).rowcount
            # An admitted or retrying one-shot still occupies its owner's quota.
            self._db.execute('UPDATE jobs SET status=?,next_run_at=? WHERE id=?',
                             ('completed' if not inserted and deadline is None else 'active', deadline, job['id']))

    def _pump(self):
        """Fill free dispatch slots, then return the earliest remaining deadline."""
        while len(self._active) < self._capacity:
            current = now()
            # In-process tasks retain their slots until the dispatcher returns.
            args = tuple(self._active)
            pending = " FROM occurrences WHERE state!='finished'"
            if args:
                pending += ' AND id NOT IN (' + ','.join('?' for _ in args) + ')'
            row = self._db.execute('SELECT *' + pending + ' ORDER BY retry_at,scheduled_at LIMIT 1',
                                   args).fetchone()
            if row is not None and row['retry_at'] <= current:
                task = asyncio.create_task(self._execute(row))
                self._active[row['id']] = task
                task.add_done_callback(lambda done, oid=row['id']: self._done(oid, done))
                continue
            job = self._db.execute('SELECT *' + _ELIGIBLE_JOBS + ' ORDER BY next_run_at LIMIT 1').fetchone()
            if job is not None and job['next_run_at'] <= current:
                self._claim(job, current)
                continue
            deadlines = ([job['next_run_at']] if job is not None else []) + ([row['retry_at']] if row is not None else [])
            return min(deadlines, default=None)
        return None  # Completion releases capacity and wakes the loop.

    async def _run(self, ready):
        if ready is not None:
            await ready.wait()
        while True:
            self._wake.clear()
            try:
                deadline = self._pump()
            except Exception:
                logger.exception('Could not schedule due work')
                deadline = now() + self.RETRY_DELAY
            if deadline is None:
                await self._wake.wait()
            else:
                try:
                    await asyncio.wait_for(self._wake.wait(), min(self.CLOCK_RECHECK, max(0., deadline - now())))
                except TimeoutError:
                    pass

    def _done(self, oid, task):
        self._active.pop(oid, None)
        if not task.cancelled() and task.exception():
            logger.error('Could not persist schedule dispatch state', exc_info=task.exception())
        self._wake.set()

    async def _commit(self, operation, *args):
        """Retry just this state transition while retaining the dispatch slot."""
        delay = self.RETRY_DELAY
        while True:
            try:
                with self._db:
                    return operation(*args)
            except sqlite3.Error:
                logger.exception('Could not persist occurrence state')
                await asyncio.sleep(delay)
                delay = min(60., delay * 2)

    def _retry_admission(self, row, recovering):
        status = self._db.execute('SELECT status FROM jobs WHERE id=?', (row['job_id'],)).fetchone()[0]
        if not recovering and status in ('paused', 'cancelled'):
            self._finish(row['id'], json.dumps({'status': 'cancelled'}))
        else:
            delay = min(60., self.RETRY_DELAY * 2 ** min(row['attempts'], 8))
            self._db.execute('UPDATE occurrences SET state=?, retry_at=? WHERE id=?',
                             ('dispatching' if recovering else 'ready', now() + delay, row['id']))

    def _finish(self, oid, encoded):
        self._db.execute("UPDATE occurrences SET state='finished',outcome=?,finished_at=? WHERE id=?",
                         (encoded, now(), oid))
        self._db.execute("""UPDATE jobs SET status='completed' WHERE status='active' AND next_run_at IS NULL
            AND id=(SELECT job_id FROM occurrences WHERE id=?)""", (oid,))

    async def _execute(self, row):
        recovering = row['state'] == 'dispatching'
        claimed = await self._commit(self._db.execute, """UPDATE occurrences SET state='dispatching',
            attempts=attempts+1 WHERE id=? AND state!='finished'""", (row['id'],))
        if not claimed.rowcount:
            return  # Paused or cancelled before this task took ownership.
        try:
            receipt = await self.dispatch(json.loads(row['snapshot']), {**_identity(row), 'recovering': recovering})
            if not isinstance(receipt, dict) or not isinstance(receipt.get('status'), str):
                raise ValueError('Dispatch requires an occurrence receipt')
            if receipt['status'] == 'retry':
                raise AdmissionRetry()
            outcome = {key: receipt[key] for key in ('status', 'run_id', 'delivery', 'error') if key in receipt}
            encoded = json.dumps(outcome, allow_nan=False)
        except AdmissionRetry:
            await self._commit(self._retry_admission, row, recovering)
            return
        except Exception as exc:
            # Unknown failures may follow external effects. Only the host can
            # positively identify a transient pre-admission rejection.
            encoded = json.dumps({'status': 'failed', 'error': type(exc).__name__})
        await self._commit(self._finish, row['id'], encoded)
