"""Transactional event and delivery persistence using SQLAlchemy Core."""
import asyncio
from contextlib import nullcontext
import json
from pathlib import Path

import sqlalchemy as sa

from . import models
from .base import (DEBUG_BODY_FIELDS, EVENT_SUMMARY_FIELDS, SESSION_PREVIEW_LENGTH,
                   NESTED_SUMMARY_FIELDS, Store)
from .delivery import SQLDeliveryStore, delivery_rows, validate_target
from .errors import StoreConflict
from .snapshots import digest


def sql_options(config):
    """The same SQL connection defaults serve Store and Bot user memory."""
    dialect = config.get('dialect', 'mysql+pymysql')
    if not isinstance(dialect, str) or not dialect.strip():
        raise ValueError('endpoints.yml: base_store.dialect must be text')
    defaults = ({'db': 'cota.db'} if dialect.startswith('sqlite') else
                {'host': '127.0.0.1', 'port': 3306, 'db': 'mysql', 'username': 'root', 'password': ''})
    keys = ('host', 'port', 'db', 'username', 'password', 'login_db', 'query')
    options = {'dialect': dialect, **defaults, **{k: config[k] for k in keys if k in config}}
    if isinstance(options['db'], Path):
        options['db'] = str(options['db'])
    if not isinstance(options['db'], str) or not options['db'].strip():
        raise ValueError('endpoints.yml: base_store.db must be text')
    return options


class SQLStore(SQLDeliveryStore, Store):
    # Keep the table classes accessible to SDK users inspecting SQLStore metadata.
    Base = models.Base
    SQLSession = models.SQLSession
    SQLEvent = models.SQLEvent
    SQLDelivery = models.SQLDelivery
    SQLSnapshot = models.SQLSnapshot
    SQLModelDebug = models.SQLModelDebug
    SQLModelDebugBody = models.SQLModelDebugBody
    SQLRunMetadata = models.SQLRunMetadata

    def __init__(self, dialect='sqlite', host=None, port=None, db='cota.db',
                 username=None, password=None, login_db=None, query=None, snapshot_interval=100, existing_only=False):
        super().__init__(snapshot_interval)
        url = sa.engine.URL.create(dialect, username=username, password=password,
                                   host=host, port=port, database=db if existing_only else login_db or db, query=query or {})
        options = {}
        if dialect.startswith('sqlite'):
            options['connect_args'] = {'check_same_thread': False}
            if db == ':memory:':
                options['poolclass'] = sa.pool.StaticPool
        self.engine = sa.create_engine(url, **options)
        if login_db and not existing_only:
            try:
                self._create_database(self.engine, db)
            finally:
                self.engine.dispose()
            self.engine = sa.create_engine(url.set(database=db), **options)
        try:
            inspector = sa.inspect(self.engine)
            for table in self.Base.metadata.sorted_tables:
                if inspector.has_table(table.name):
                    existing = {column['name'] for column in inspector.get_columns(table.name)}
                    missing = set(table.c.keys()) - existing
                    if missing:
                        raise ValueError(f'Incompatible Store schema: {table.name}; missing columns: {", ".join(sorted(missing))}')
                elif existing_only:
                    raise ValueError(f'Missing Store table: {table.name}')
            if not existing_only:
                self.Base.metadata.create_all(self.engine)
        except Exception:
            self.engine.dispose()
            raise
        self._io_lock = asyncio.Lock()
        sqlite = self.engine.dialect.name == 'sqlite'
        database = self.engine.url.database or ''
        self.durable_inputs = not sqlite or bool(database and database != ':memory:' and
            not database.startswith('file::memory:') and self.engine.url.query.get('mode') != 'memory')
        if sqlite and self.durable_inputs:
            database = Path(self.engine.url.database).resolve()
            self._execution_directory = database.parent / '.cota' / 'executors' / digest(str(database))

    def close(self):
        self.engine.dispose()

    @staticmethod
    def _create_database(engine, db):
        import re
        if not re.fullmatch(r'[a-zA-Z0-9_-]+', db):
            raise ValueError(f'Invalid database name: {db}')
        from psycopg2 import sql
        with engine.connect().execution_options(isolation_level='AUTOCOMMIT') as conn:
            cursor = conn.connection.cursor()
            try:
                cursor.execute('SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s', (db,))
                if not cursor.fetchone():
                    cursor.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(db)))
            finally:
                cursor.close()

    async def _io(self, func, *args):
        # Also serializes access to the single connection used by in-memory SQLite.
        # Drain a cancelled transaction before releasing this local lock.
        async with self._io_lock:
            task = asyncio.create_task(asyncio.to_thread(func, *args))
            try:
                return await asyncio.shield(task)
            except asyncio.CancelledError:
                await task
                raise

    async def save(self, dst, delivery_target=None):
        target = validate_target(delivery_target)
        data = self._write_data(dst, target)
        revision = await self._io(self._save, data, target)
        self._mark_saved(dst, data, revision)

    async def _save_model_debug(self, session_id, request_id, data):
        def write():
            table = self.SQLModelDebug.__table__
            bodies = self.SQLModelDebugBody.__table__
            match = (table.c.session_id == session_id, table.c.request_id == request_id)
            body_match = (bodies.c.session_id == session_id, bodies.c.request_id == request_id)
            with self.engine.begin() as conn:
                raw = conn.execute(sa.select(table.c.data).where(*match)).scalar_one_or_none()
                previous = json.loads(raw) if raw is not None else {}
                stages = dict(conn.execute(sa.select(bodies.c.field, bodies.c.stage).where(*body_match)).all())
                stage = data.get('request_stage', previous.get('request_stage', 'adapter'))
                for field in DEBUG_BODY_FIELDS:
                    if field not in data:
                        continue
                    upgrade = field == 'request' and stage == 'provider' and stages.get(field) != 'provider'
                    if field in stages and not upgrade:
                        continue
                    payload = json.dumps(data[field], ensure_ascii=False, allow_nan=False)
                    if field in stages:
                        conn.execute(bodies.update().where(*body_match, bodies.c.field == field)
                                     .values(stage=stage, data=payload))
                    else:
                        conn.execute(bodies.insert().values(session_id=session_id, request_id=request_id,
                                     field=field, stage=stage, data=payload))
                previous.update({k: v for k, v in data.items() if k not in DEBUG_BODY_FIELDS})
                small = {k: v for k, v in previous.items() if k not in DEBUG_BODY_FIELDS or k not in data}
                values = {k: small.get(k) for k in ('run_id', 'purpose', 'status', 'started_at')}
                values['data'] = json.dumps(small, ensure_ascii=False, allow_nan=False)
                if raw is None:
                    conn.execute(table.insert().values(session_id=session_id, request_id=request_id, **values))
                else:
                    conn.execute(table.update().where(*match).values(**values))
        await self._io(write)

    async def model_debug(self, session_id, request_id):
        def read():
            table = self.SQLModelDebug.__table__
            bodies = self.SQLModelDebugBody.__table__
            with self.engine.connect() as conn:
                raw = conn.execute(sa.select(table.c.data).where(table.c.session_id == session_id,
                    table.c.request_id == request_id)).scalar_one_or_none()
                if raw is None:
                    return None
                record = json.loads(raw)
                record.update({field: json.loads(data) for field, data in conn.execute(
                    sa.select(bodies.c.field, bodies.c.data).where(bodies.c.session_id == session_id,
                                                                  bodies.c.request_id == request_id))})
                return record
        return await self._io(read)

    async def _model_debug_headers(self, session_id, limit):
        def read():
            table = self.SQLModelDebug.__table__
            with self.engine.connect() as conn:
                return [dict(row) for row in conn.execute(sa.select(table.c.request_id, table.c.run_id,
                    table.c.purpose, table.c.status, table.c.started_at).where(table.c.session_id == session_id)
                    .order_by(table.c.started_at.desc()).limit(limit)).mappings()]
        return await self._io(read)

    async def run_metadata(self, session_id, run_id):
        def read():
            table = self.SQLRunMetadata.__table__
            with self.engine.connect() as conn:
                raw = conn.execute(sa.select(table.c.data).where(
                    table.c.session_id == session_id, table.c.run_id == run_id)).scalar_one_or_none()
                return json.loads(raw) if raw is not None else None
        return await self._io(read)

    async def event_by_id(self, session_id, event_id):
        def read():
            table = self.SQLEvent.__table__
            with self.engine.connect() as conn:
                row = conn.execute(sa.select(table).where(
                    table.c.session_id == session_id, table.c.event_id == event_id)).mappings().first()
                return self._event(row) if row is not None else None
        return await self._io(read)

    def _read_runs(self, conn, session_id):
        table = self.SQLRunMetadata.__table__
        return {row.run_id: json.loads(row.data) for row in conn.execute(
            sa.select(table.c.run_id, table.c.data).where(table.c.session_id == session_id))}

    @staticmethod
    def _decode_snapshot(raw):
        if raw is None:
            return None
        try:
            return json.loads(raw)
        except (ValueError, TypeError):
            return {}  # Invalid cache: load falls back to the event stream.

    def _write_events(self, conn, metadata, facts):
        sessions, events = self.SQLSession.__table__, self.SQLEvent.__table__
        sid, previous = metadata['session_id'], metadata['revision'] - 1
        if previous:
            result = conn.execute(sessions.update().where(sessions.c.session_id == sid,
                                  sessions.c.revision == previous).values(**metadata))
            if result.rowcount != 1:
                raise StoreConflict(f'Concurrent session revision: {sid}')
        else:
            try:
                conn.execute(sessions.insert().values(**metadata))
            except sa.exc.IntegrityError as exc:
                raise StoreConflict(f'Concurrent session revision: {sid}') from exc
        rows = [{**e, 'session_id': sid, 'payload': json.dumps(e['payload'], ensure_ascii=False, allow_nan=False)}
                for e in facts]
        if rows:
            conn.execute(events.insert(), rows)

    async def _commit_group_input(self, metadata, row):
        def write():
            with self.engine.begin() as conn:
                self._write_events(conn, metadata, [row])
        try:
            await self._io(write)
        except sa.exc.IntegrityError as error:
            if await self.event_by_id(metadata['session_id'], row['event_id']) is not None:
                raise ValueError(f"duplicate event_id: {row['event_id']}") from error
            raise

    def _save(self, data, delivery_target=None):
        sessions, snapshots = self.SQLSession.__table__, self.SQLSnapshot.__table__
        sid = data['session_id']
        with self.engine.begin() as conn:
            old = conn.execute(sa.select(sessions).where(sessions.c.session_id == sid)).mappings().first()
            old_runs = self._read_runs(conn, sid)
            metadata, snapshot, count = self._prepare_commit(data, old, old_runs)
            if metadata is None:
                return old['revision']
            self._write_events(conn, metadata, data['events'][count:])
            pending = delivery_rows(sid, data['events'][count:], delivery_target, data['send_chat_ids'])
            if pending:
                conn.execute(self.SQLDelivery.__table__.insert(), pending)
            new_runs = [{'session_id': sid, 'run_id': run,
                         'data': json.dumps(value, ensure_ascii=False, allow_nan=False)}
                        for run, value in data['run_metadata'].items() if run not in old_runs]
            if new_runs:
                conn.execute(self.SQLRunMetadata.__table__.insert(), new_runs)
            if snapshot is not None:
                # The session revision update above serializes snapshot writers.
                conn.execute(snapshots.delete().where(snapshots.c.session_id == sid))
                conn.execute(snapshots.insert().values(session_id=sid, last_sequence=snapshot['last_sequence'],
                                                      data=json.dumps(snapshot, ensure_ascii=False, allow_nan=False)))
        self._emit_saved(data, count)
        return metadata['revision']

    @staticmethod
    def _event(row):
        data = dict(row)
        data.pop('session_id')
        data['payload'] = json.loads(data['payload'])
        return data

    async def _read(self, session_id):
        return await self._io(self._read_sync, session_id)

    def _read_sync(self, session_id):
        sessions, snapshots, events = self.SQLSession.__table__, self.SQLSnapshot.__table__, self.SQLEvent.__table__
        # All SELECTs must see one commit, including on PostgreSQL's default
        # READ COMMITTED connections. Set isolation before SQL autobegins.
        with self.engine.connect() as conn:
            if self.engine.dialect.name == 'sqlite':
                conn.exec_driver_sql('BEGIN')
            elif self.engine.dialect.name in ('mysql', 'postgresql'):
                conn = conn.execution_options(isolation_level='REPEATABLE READ')
            with conn.begin() if not conn.in_transaction() else nullcontext():
                metadata = conn.execute(sa.select(sessions).where(sessions.c.session_id == session_id)).mappings().first()
                if metadata is None:
                    return None
                raw = conn.execute(sa.select(snapshots.c.data).where(snapshots.c.session_id == session_id)).scalar_one_or_none()
                rows = conn.execute(sa.select(events).where(events.c.session_id == session_id,
                                    events.c.sequence <= metadata['last_sequence']).order_by(events.c.sequence)).mappings()
                return (dict(metadata), self._decode_snapshot(raw), [self._event(row) for row in rows],
                        self._read_runs(conn, session_id))

    async def _conversation_ids(self, user_id):
        def query():
            table = self.SQLSession.__table__
            with self.engine.connect() as conn:
                return list(conn.scalars(sa.select(table.c.session_id).where(table.c.user_id == user_id).order_by(table.c.updated_at.desc())))
        return await self._io(query)

    async def session_metadata(self, session_id):
        def query():
            table = self.SQLSession.__table__
            with self.engine.connect() as conn:
                row = conn.execute(sa.select(table).where(table.c.session_id == session_id)).mappings().first()
                return dict(row) if row else None
        return await self._io(query)

    async def _session_page(self, after, limit, order):
        def query():
            table = self.SQLSession.__table__
            statement = sa.select(table.c.session_id, table.c.user_id, table.c.revision,
                                  table.c.last_sequence, table.c.updated_at)
            if order == 'recent':
                if after is not None:
                    stamp, sid = after
                    statement = statement.where(sa.or_(table.c.updated_at < stamp,
                        sa.and_(table.c.updated_at == stamp, table.c.session_id > sid)))
                page = statement.order_by(table.c.updated_at.desc(), table.c.session_id).limit(limit).subquery()
                events = self.SQLEvent.__table__
                payload = self._json_payload(events)
                # Find only this page's first user events, using the session/type/sequence index.
                first = (sa.select(sa.func.min(events.c.sequence)).where(
                    events.c.session_id == page.c.session_id, events.c.type == 'user_utter').correlate(page).scalar_subquery())
                opening = page.outerjoin(events, sa.and_(events.c.session_id == page.c.session_id, events.c.sequence == first))
                statement = sa.select(page,
                    sa.func.substr(payload['text'].as_string(), 1, SESSION_PREVIEW_LENGTH).label('opening_text'),
                    sa.func.substr(payload['attachments', 0, 'name'].as_string(), 1, SESSION_PREVIEW_LENGTH).label('opening_file')
                ).select_from(opening).order_by(page.c.updated_at.desc(), page.c.session_id)
            else:
                if after is not None:
                    statement = statement.where(table.c.session_id > after)
                statement = statement.order_by(table.c.session_id).limit(limit)
            with self.engine.connect() as conn:
                return [dict(row) for row in conn.execute(statement).mappings()]
        return await self._io(query)

    def _json_payload(self, table):
        return (sa.cast(table.c.payload, sa.JSON) if self.engine.dialect.name == 'postgresql'
                else sa.type_coerce(table.c.payload, sa.JSON))

    async def snapshot(self, session_id):
        def query():
            table = self.SQLSnapshot.__table__
            with self.engine.connect() as conn:
                raw = conn.execute(sa.select(table.c.data).where(table.c.session_id == session_id)).scalar_one_or_none()
                return self._decode_snapshot(raw)
        return await self._io(query)

    async def _event_headers(self, session_id, after_sequence, limit, *, kinds=None, run_id=None, descending=False):
        def query():
            table = self.SQLEvent.__table__
            columns = [c for c in table.c if c.name not in ('session_id', 'payload')]
            # Extract bounded scalars in SQL: large model/tool bodies never cross
            # the database connection during polling (SQLite, MySQL, PostgreSQL).
            payload = self._json_payload(table)
            for key in EVENT_SUMMARY_FIELDS:
                value = payload[NESTED_SUMMARY_FIELDS[key]] if key in NESTED_SUMMARY_FIELDS else payload[key]
                scalar = value.as_string()
                # Only display text is shortened. IDs must stay exact for links
                # and call grouping, including long provider-generated call IDs.
                scalar = sa.func.substr(scalar, 1, 200) if key == 'text' else sa.cast(scalar, sa.Text)
                columns.append(scalar.label('summary_' + key))
            stmt = sa.select(*columns).where(table.c.session_id == session_id,
                    table.c.sequence > after_sequence)
            if kinds is not None:
                stmt = stmt.where(table.c.type.in_(kinds))
            if run_id is not None:
                stmt = stmt.where(table.c.run_id == run_id)
            stmt = stmt.order_by(table.c.sequence.desc() if descending else table.c.sequence).limit(limit)
            with self.engine.connect() as conn:
                result = []
                for row in conn.execute(stmt).mappings():
                    header = dict(row)
                    header['summary'] = {key: value for key in EVENT_SUMMARY_FIELDS
                        if (value := header.pop('summary_' + key)) is not None}
                    result.append(header)
                return result
        return await self._io(query)

    async def _query_events(self, session_id, *, kinds=None, run_id=None, after_sequence=0,
                            offset=0, limit=None, descending=False, before_sequence=None):
        def query():
            table = self.SQLEvent.__table__
            stmt = sa.select(table).where(table.c.session_id == session_id, table.c.sequence > after_sequence)
            if before_sequence is not None:
                stmt = stmt.where(table.c.sequence < before_sequence)
            if kinds is not None:
                stmt = stmt.where(table.c.type.in_(kinds))
            if run_id is not None:
                stmt = stmt.where(table.c.run_id == run_id)
            stmt = stmt.order_by(table.c.sequence.desc() if descending else table.c.sequence).offset(offset)
            if limit is not None:
                stmt = stmt.limit(limit)
            with self.engine.connect() as conn:
                return [self._event(row) for row in conn.execute(stmt).mappings()]
        return await self._io(query)

    async def message_count(self, session_id, *, after=0, through=None, exclude_sender=None):
        def query():
            table = self.SQLEvent.__table__
            stmt = sa.select(sa.func.count()).select_from(table).where(
                table.c.session_id == session_id, table.c.sequence > after,
                table.c.type.in_(('user_utter', 'bot_utter')))
            if through is not None:
                stmt = stmt.where(table.c.sequence <= through)
            if exclude_sender is not None:
                payload = self._json_payload(table)
                sender = payload['metadata']['sender_id'].as_string()
                stmt = stmt.where(sa.or_(table.c.type != 'user_utter', sender.is_(None), sender != exclude_sender))
            with self.engine.connect() as conn:
                return conn.scalar(stmt)
        return await self._io(query)

    async def unstarted_inputs(self, *, session_id=None, after=None, limit=100):
        def query():
            table = self.SQLEvent.__table__
            runs = table.alias('started_runs')
            started = sa.exists(sa.select(1).where(runs.c.session_id == table.c.session_id,
                runs.c.type == 'run_started', self._json_payload(runs)['input_event_id'].as_string() == table.c.event_id))
            stmt = sa.select(table).where(table.c.type == 'user_utter',
                self._json_payload(table)['metadata']['accepted'].as_boolean().is_(True), ~started)
            if session_id is not None:
                stmt = stmt.where(table.c.session_id == session_id)
            if after is not None:
                stmt = stmt.where(sa.or_(table.c.session_id > after[0],
                    sa.and_(table.c.session_id == after[0], table.c.sequence > after[1])))
            stmt = stmt.order_by(table.c.session_id, table.c.sequence).limit(limit)
            with self.engine.connect() as conn:
                return [{'session_id': row['session_id'], **self._event(row)} for row in conn.execute(stmt).mappings()]
        return await self._io(query)
