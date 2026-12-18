"""Backend-independent Store contracts, write preparation and read projections."""
import asyncio
from copy import deepcopy
import math
import time
from typing import Dict
from weakref import WeakKeyDictionary, WeakValueDictionary

from cota.dst import DST
from cota.events.utils.history import EventDigest

from .admission import InputAdmissionMixin
from .errors import StoreConflict
from .execution import ExecutionMixin
from .snapshots import digest, make_snapshot


# Small scalar fields for an execution index; never include prompts/tool bodies.
EVENT_SUMMARY_FIELDS = ('text', 'tool_call_id', 'tool', 'skill', 'status', 'request_id',
                        'request_sequence', 'purpose',
                        'result_event_id', 'input_event_id', 'error_type',
                        'resource_kind', 'resource_skill', 'delegation_bot')
NESTED_SUMMARY_FIELDS = {'resource_kind': ('resource', 'kind'), 'resource_skill': ('resource', 'skill'),
                          'delegation_bot': ('delegation', 'bot')}
DEBUG_BODY_FIELDS = ('request', 'preparation', 'response', 'provider_response')
SESSION_PREVIEW_LENGTH = 120


def event_header(event):
    header = {k: v for k, v in event.items() if k != 'payload'}
    values = dict(event['payload'])
    for key, (parent, field) in NESTED_SUMMARY_FIELDS.items():
        nested = event['payload'].get(parent)
        values[key] = nested.get(field) if isinstance(nested, dict) else None
    header['summary'] = {
        key: str(int(value)) if isinstance(value, bool) else (str(value)[:200] if key == 'text' else str(value))
        for key in EVENT_SUMMARY_FIELDS
        if (value := values.get(key)) is not None
        and isinstance(value, (str, int, float, bool))
    }
    return header


class Store(InputAdmissionMixin, ExecutionMixin):
    # A recovering scheduler can rely on an absent input only if the same Store
    # kept the committed intake and execution facts across process restart.
    durable_inputs = False

    def __init__(self, snapshot_interval=100):
        if type(snapshot_interval) is not int or snapshot_interval < 1:
            raise ValueError('snapshot_interval must be a positive integer')
        self.snapshot_interval = snapshot_interval
        self._locks = WeakValueDictionary()
        self._debug_log = None
        # Admission is volatile; only committed user/run events survive restart.
        self._inputs = {}
        self._input_locks = WeakValueDictionary()
        # Lifetime follows the detached execution, not every historical session.
        self._execution_commits = WeakKeyDictionary()
        self._event_digests = {}
        self._execution_directory = None

    def enable_debug_log(self, path):
        from cota.execution_logging import ExecutionLog
        self._debug_log = ExecutionLog(path)
        return self._debug_log.path

    @property
    def debug_enabled(self):
        return self._debug_log is not None

    async def save_model_debug(self, session_id, request_id, data):
        """Merge optional diagnostic fields; large bodies are write-once.

        An adapter request may be upgraded once to its actual provider payload.
        Status/transport/linkage updates need not carry request bodies again.
        Diagnostics never participate in state recovery or stop execution.
        """
        if not self.debug_enabled:
            return
        import logging
        try:
            await self._save_model_debug(session_id, request_id, deepcopy(data))
        except Exception as error:
            logging.getLogger(__name__).warning('Cannot save model diagnostics (%s)', type(error).__name__)

    async def model_debug(self, session_id, request_id):
        raise NotImplementedError

    async def model_debug_headers(self, session_id, limit=100):
        if type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Invalid diagnostic page size')
        return await self._model_debug_headers(session_id, limit)

    def _emit_saved(self, data, previous_count):
        from cota.execution_logging import emit_committed
        emit_committed(data['session_id'], data['events'][previous_count:], self._debug_log)

    def session_lock(self, session_id):
        lock = self._locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[session_id] = lock
        return lock

    @staticmethod
    def create(endpoint_config: Dict, *, existing_only=False) -> "Store":
        from .memory import MemoryStore
        from .sql import SQLStore, sql_options

        kind = endpoint_config.get('type', 'memory')
        interval = endpoint_config.get('snapshot_interval', 100)
        if not kind or kind.lower() == 'memory':
            return MemoryStore(snapshot_interval=interval)
        if kind.lower() != 'sql':
            raise ValueError(f'Unknown Store type: {kind}')
        return SQLStore(snapshot_interval=interval, existing_only=existing_only, **sql_options(endpoint_config))

    def _write_data(self, dst, delivery_target):
        data = dst.commit_data()
        # A send_message tool start may belong to an earlier checkpoint. Resolve
        # its provenance from the same immutable history as this write set.
        send_chat_ids = {}
        if delivery_target is not None:
            for event in data['events']:
                if event['type'] == 'bot_utter' and (chat_id := dst.send_message_chat_id(event['event_id'])):
                    send_chat_ids[event['event_id']] = chat_id
        data['send_chat_ids'] = send_chat_ids
        boundary = any(e['type'] == 'run_finished' for e in data['events'])
        data['snapshot'] = (make_snapshot(dst) if data['events'] and (
            boundary or data['last_sequence'] - data['snapshot_sequence'] >= self.snapshot_interval) else None)
        return data

    def _prepare_commit(self, data, old, old_runs):
        revision = (old or {}).get('revision', 0)
        if revision != data['revision']:
            raise StoreConflict(f"Stale session revision: {data['session_id']}")
        count = (old or {}).get('last_sequence', 0)
        if count > data['last_sequence'] or count < data['base_sequence']:
            raise ValueError('Cannot edit or delete persisted event facts')
        offset = count - data['base_sequence']
        if old and data['prefix_hashes'][offset] != old['events_hash']:
            raise ValueError('Cannot edit or delete persisted event facts')
        if any(data['run_metadata'].get(run) != value for run, value in old_runs.items()):
            raise ValueError('Cannot edit or delete persisted run metadata')
        new_events = data['events'][offset:]
        if old and not new_events and data['run_metadata'] == old_runs:
            return None, None, offset
        metadata = {'session_id': data['session_id'], 'user_id': data['user_id'],
                    'revision': revision + 1, 'last_sequence': data['last_sequence'],
                    'events_hash': data['events_hash'], 'updated_at': time.time()}
        return metadata, data['snapshot'], offset

    def _remember_digest(self, session_id, prefix):
        # Only hash state, never DST, user text or an unbounded set of sessions.
        cache = self._event_digests
        cache.pop(session_id, None)
        if len(cache) >= 1024:
            cache.pop(next(iter(cache)))
        cache[session_id] = prefix

    def _mark_saved(self, dst, data, revision):
        snapshot = data['snapshot']
        dst.mark_persisted(revision=revision, sequence=data['last_sequence'],
                           snapshot_sequence=snapshot['last_sequence'] if snapshot is not None else None)

        if len(dst.events) == data['last_sequence']:
            self._remember_digest(dst.session_id, dst.copy_event_digest())

    async def save(self, dst, delivery_target=None):
        raise NotImplementedError

    async def append_conversation_event(self, session_id, event, agent=None):
        """Append an input fact without sharing the producer's mutable event."""
        from cota.events import Event
        fact = Event.from_dict(event.as_dict())
        fact.sequence = None
        async with self.session_lock(session_id):
            if fact.type == 'user_utter' and fact.metadata.get('mode') == 'group':
                return await self._append_group_input(session_id, fact)
            canonical = await self.load(session_id, agent=agent)
            if canonical is None:
                canonical = DST(session_id, agent)
            canonical.apply_event(fact)
            await self.save(canonical)
            return fact.as_dict()

    async def _group_prefix(self, session_id, old):
        if not old:
            return EventDigest()
        count = old['last_sequence']
        cached = self._event_digests.get(session_id)
        if cached and cached.sequence == count and cached.hexdigest() == old['events_hash']:
            return cached.copy()

        # A finished SHA-256 cannot be resumed from its hex string. On cold
        # start or eviction, verify the existing rows once in bounded pages.
        prefix = EventDigest()
        while prefix.sequence < count:
            rows = await self.events(session_id, after_sequence=prefix.sequence,
                                     limit=min(256, count - prefix.sequence))
            if not rows:
                raise ValueError('Incomplete persisted event stream')
            for row in rows:
                prefix.append(row)
        if prefix.hexdigest() != old['events_hash']:
            raise ValueError('Persisted event stream does not match session metadata')
        return prefix

    async def _append_group_input(self, session_id, fact):
        """A group utterance never changes the session owner or execution metadata."""
        from cota.events.utils.context import user_content
        user_content(fact)  # Validate the same speaker projection used on replay.
        old = await self.session_metadata(session_id)
        prefix = await self._group_prefix(session_id, old)
        fact.sequence = prefix.sequence + 1
        row = fact.as_dict()
        prefix.append(row)
        metadata = {'session_id': session_id, 'user_id': (old or {}).get('user_id'),
                    'revision': (old or {}).get('revision', 0) + 1, 'last_sequence': prefix.sequence,
                    'events_hash': prefix.hexdigest(), 'updated_at': time.time()}
        await self._commit_group_input(metadata, row)
        self._remember_digest(session_id, prefix)
        self._emit_saved({'session_id': session_id, 'events': [row]}, 0)
        return row

    async def _commit_group_input(self, metadata, row):
        raise NotImplementedError

    async def _read(self, session_id):
        """Read session metadata, snapshot, events and run metadata consistently."""
        raise NotImplementedError

    async def load(self, session_id, agent=None):
        record = await self._read(session_id)
        if record and len(record[2]) > 256:
            # Long replays must not block intake for other conversations.
            return await asyncio.to_thread(self._restore, session_id, record, agent)
        return self._restore(session_id, record, agent)

    @staticmethod
    def _restore(session_id, record, agent=None):
        if record is None:
            return None
        metadata, snapshot, events, runs = record
        if len(events) != metadata['last_sequence'] or digest(events) != metadata['events_hash']:
            raise ValueError('Persisted event stream does not match session metadata')
        tracker = DST.from_events(session_id, events, agent, snapshot=snapshot, run_metadata=runs)
        tracker.mark_persisted(revision=metadata['revision'], sequence=len(events))
        return tracker

    async def inspect_state(self, session_id):
        """On-demand state view; expensive validation/replay runs off the event loop."""
        record = await self._read(session_id)
        def restore():
            tracker = self._restore(session_id, record)
            if tracker is None:
                return None
            return {'session_id': session_id, 'revision': tracker.revision,
                    'last_sequence': len(tracker.events), 'state': tracker.state_dict()}
        return await asyncio.to_thread(restore)

    async def execution_progress(self, session_id):
        """Last observed execution phase, not an executor lease/liveness claim.

        Poll only small headers. No history replay, diagnostic image bodies or
        heartbeat events are needed, including for remote service sessions.
        """
        runs = await self._event_headers(session_id, 0, 1, kinds=('run_started',), descending=True)
        if not runs:
            return {'status': 'idle', 'phase': 'idle'}
        start = runs[0]
        finished = await self._event_headers(session_id, start['sequence'], 1,
            kinds=('run_finished',), run_id=start['run_id'], descending=True)
        latest = finished[0] if finished else start
        status = latest['summary'].get('status', 'running')
        result = {'run_id': latest['run_id'], 'status': status, 'phase': status,
                  'since': latest['timestamp']}
        if latest['type'] == 'run_finished':
            result['duration_seconds'] = max(0, latest['timestamp'] - start['timestamp'])
            if latest['summary'].get('error_type'):
                result['error_type'] = latest['summary']['error_type']
            return result
        tools = await self._event_headers(session_id, latest['sequence'], 1,
            kinds=('tool_started', 'tool_result'), run_id=latest['run_id'], descending=True)
        if tools and tools[0]['type'] == 'tool_started':
            return {**result, 'phase': 'tool', 'tool': tools[0]['summary'].get('tool'),
                    'since': tools[0]['timestamp']}
        requests = await self.model_debug_headers(session_id, limit=1) if self.debug_enabled else []
        request = next((r for r in requests if r.get('run_id') == latest['run_id'] and r['status'] == 'running'), None)
        if request:
            return {**result, 'phase': 'compaction' if request['purpose'] == 'compaction' else 'model',
                    'request_id': request['request_id'], 'since': request['started_at']}
        return {**result, 'phase': 'preparing', 'since': tools[0]['timestamp'] if tools else latest['timestamp']}

    async def session_metadata(self, session_id):
        """Read a session cursor without hydrating its history."""
        raise NotImplementedError

    async def session_page(self, *, after=None, limit=100, order='id'):
        """The recent view also projects a short excerpt of the first user utterance."""
        if order not in ('id', 'recent') or type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError('Expected a session cursor and 1 <= limit <= 100')
        key = after
        if after is not None:
            if not isinstance(after, str) or not after or len(after) > (300 if order == 'recent' else 255):
                raise ValueError('Invalid session cursor')
            if order == 'recent':
                stamp, _, sid = after.partition(':')
                if not 1 <= len(sid) <= 255 or not math.isfinite(time_key := float(stamp)):
                    raise ValueError('Invalid recent session cursor')
                key = (time_key, sid)
        rows = await self._session_page(key, limit + 1, order)
        page = rows[:limit]
        if order == 'recent':
            for row in page:
                text, filename = row.pop('opening_text'), row.pop('opening_file')
                row['preview'] = (text or '').strip() or filename or ''
        cursor = after
        if page:
            last = page[-1]
            cursor = f"{last['updated_at']}:{last['session_id']}" if order == 'recent' else last['session_id']
        return {'sessions': page, 'cursor': cursor, 'has_more': len(rows) > limit}

    async def event_headers(self, session_id, *, after_sequence=0, limit=100, run_id=None):
        """Bounded execution index; full event payloads are fetched separately."""
        if type(after_sequence) is not int or after_sequence < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Expected after_sequence >= 0 and 1 <= limit <= 1000')
        return await self._event_headers(session_id, after_sequence, limit, run_id=run_id)

    async def export_session(self, session_id):
        """Export state and history for inspection; use load() to resume execution."""
        tracker = await self.load(session_id)
        return tracker.as_dict() if tracker is not None else None

    async def snapshot(self, session_id):
        record = await self._read(session_id)
        return deepcopy(record[1]) if record else None

    async def export_conversations(self, user_id):
        return [await self.export_session(sid) for sid in await self._conversation_ids(user_id)]

    async def history(self, session_id, *, include_execution=False, offset=0, limit=100):
        if type(offset) is not int or offset < 0 or type(limit) is not int or not 1 <= limit <= 1000:
            raise ValueError('Expected offset >= 0 and 1 <= limit <= 1000')
        return await self._query_events(session_id, kinds=None if include_execution else ('user_utter', 'bot_utter'),
                                        offset=offset, limit=limit)

    async def events(self, session_id, run_id=None, after_sequence=0, limit=100):
        if (type(after_sequence) is not int or after_sequence < 0 or
                type(limit) is not int or not 1 <= limit <= 1000):
            raise ValueError('Expected after_sequence >= 0 and 1 <= limit <= 1000')
        if run_id is not None and (not isinstance(run_id, str) or not run_id):
            raise ValueError('run_id must be a nonempty string or None')
        return await self._query_events(session_id, run_id=run_id, after_sequence=after_sequence, limit=limit)

    async def utterances(self, session_id, *, after=0, before=None, latest=False, limit=100, run_id=None):
        """Read conversation facts by sequence, without fetching tools or replaying DST."""
        if (type(after) is not int or after < 0 or
                (before is not None and (type(before) is not int or before < 1)) or
                type(limit) is not int or not 1 <= limit <= 1000):
            raise ValueError('Invalid conversation cursor or page size')
        return await self._query_events(session_id, kinds=('user_utter', 'bot_utter'), run_id=run_id,
                                        after_sequence=after, before_sequence=before, descending=latest, limit=limit)

    async def first_user_utter(self, session_id):
        rows = await self._query_events(session_id, kinds=('user_utter',), limit=1)
        return rows[0] if rows else None

    async def latest_utterance_before(self, session_id, kind, before):
        if kind not in ('user_utter', 'bot_utter'):
            raise ValueError('Expected a user or Bot utterance')
        rows = await self._query_events(session_id, kinds=(kind,), before_sequence=before,
                                        descending=True, limit=1)
        return rows[0] if rows else None

    async def latest_bot_utter(self, session_id, run_id):
        rows = await self._query_events(session_id, kinds=('bot_utter',), run_id=run_id,
                                        descending=True, limit=1)
        return rows[0] if rows else None

    async def run_start(self, session_id, run_id):
        rows = await self._event_headers(session_id, 0, 1, kinds=('run_started',), run_id=run_id)
        return rows[0] if rows else None

    async def trace(self, session_id, run_id):
        from cota.trace import build_trace
        record = await self._read(session_id)
        return build_trace(record[2] if record else [], run_id)

    async def run_metadata(self, session_id, run_id):
        """Original Skill catalog for a run; optional discovery detail is Debug-only."""
        raise NotImplementedError

    async def event_by_id(self, session_id, event_id):
        """Read a single immutable fact for provenance links without restoring DST."""
        raise NotImplementedError

    async def latest_utter(self, session_ids):
        result = []
        for sid in session_ids:
            result.extend(await self.utterances(sid, latest=True, limit=1))
        return result
