"""In-memory Store with atomic, detached writes."""
from copy import deepcopy
import heapq
from itertools import islice

from .base import DEBUG_BODY_FIELDS, SESSION_PREVIEW_LENGTH, Store, event_header
from .errors import StoreConflict
from .delivery import MemoryDeliveryStore, delivery_rows, validate_target


class MemoryStore(MemoryDeliveryStore, Store):
    def __init__(self, snapshot_interval=100):
        super().__init__(snapshot_interval)
        self.sessions = {}
        self.delivery_rows = {}
        self._delivery_ordinal = 0
        self.event_rows = {}
        self._by_id = {}
        self.snapshots = {}
        self.model_records = {}
        self.run_records = {}

    async def run_metadata(self, session_id, run_id):
        return deepcopy(self.run_records.get(session_id, {}).get(run_id))

    async def event_by_id(self, session_id, event_id):
        return deepcopy(self._by_id.get((session_id, event_id)))

    def _append_rows(self, sid, rows):
        self.event_rows.setdefault(sid, []).extend(rows)
        self._by_id.update(((sid, row['event_id']), row) for row in rows)

    async def _commit_group_input(self, metadata, row):
        sid = metadata['session_id']
        if self.sessions.get(sid, {}).get('revision', 0) != metadata['revision'] - 1:
            raise StoreConflict(f'Concurrent session revision: {sid}')
        if (sid, row['event_id']) in self._by_id:
            raise ValueError(f"duplicate event_id: {row['event_id']}")
        self._append_rows(sid, [deepcopy(row)])
        self.sessions[sid] = metadata

    async def _save_model_debug(self, session_id, request_id, data):
        record = self.model_records.setdefault((session_id, request_id), {})
        upgrade = data.get('request_stage') == 'provider' and record.get('request_stage') != 'provider'
        record.update({k: v for k, v in data.items() if k not in DEBUG_BODY_FIELDS
                       or k not in record or k == 'request' and upgrade})

    async def model_debug(self, session_id, request_id):
        return deepcopy(self.model_records.get((session_id, request_id)))

    async def _model_debug_headers(self, session_id, limit):
        rows = [data for (sid, _), data in self.model_records.items() if sid == session_id]
        rows.sort(key=lambda row: row['started_at'], reverse=True)
        return [{k: row.get(k) for k in ('request_id', 'run_id', 'purpose', 'status', 'started_at')}
                for row in rows[:limit]]

    async def save(self, dst, delivery_target=None):
        target = validate_target(delivery_target)
        data = self._write_data(dst, target)
        metadata, snapshot, count = self._prepare_commit(data, self.sessions.get(dst.session_id),
                                                        self.run_records.get(dst.session_id, {}))
        if metadata is None:
            self._mark_saved(dst, data, dst.revision)
            return
        new_events = deepcopy(data['events'][count:])
        new_runs = deepcopy(data['run_metadata'])
        pending = delivery_rows(dst.session_id, new_events, target, data['send_chat_ids'])
        for ordinal, row in enumerate(pending, self._delivery_ordinal + 1):
            row['id'] = ordinal
        # Prepare all fallible data before the atomic in-memory commit; no await.
        self._append_rows(dst.session_id, new_events)
        self.delivery_rows.update({(row['session_id'], row['event_id']): row for row in pending})
        self._delivery_ordinal += len(pending)
        self.sessions[dst.session_id] = metadata
        self.run_records[dst.session_id] = new_runs
        if snapshot is not None:
            self.snapshots[dst.session_id] = snapshot
        self._mark_saved(dst, data, metadata['revision'])
        self._emit_saved(data, count)

    async def _read(self, session_id):
        if session_id not in self.sessions:
            return None
        return deepcopy((self.sessions[session_id], self.snapshots.get(session_id),
                         self.event_rows[session_id], self.run_records.get(session_id, {})))

    async def session_metadata(self, session_id):
        return deepcopy(self.sessions.get(session_id))

    async def _session_page(self, after, limit, order):
        recent = order == 'recent'
        def sort_key(sid):
            return (-self.sessions[sid]['updated_at'], sid) if recent else sid
        boundary = (-after[0], after[1]) if recent and after else after
        keys = heapq.nsmallest(limit, (sid for sid in self.sessions if boundary is None or sort_key(sid) > boundary),
                               key=sort_key)
        rows = [{key: self.sessions[sid].get(key) for key in
                 ('session_id', 'user_id', 'revision', 'last_sequence', 'updated_at')} for sid in keys]
        if recent:
            for row in rows:
                first = next((e['payload'] for e in self.event_rows[row['session_id']] if e['type'] == 'user_utter'), {})
                attachment = next(iter(first.get('attachments', [])), {})
                row['opening_text'] = first.get('text', '')[:SESSION_PREVIEW_LENGTH]
                row['opening_file'] = attachment.get('name', '')[:SESSION_PREVIEW_LENGTH]
        return rows

    async def snapshot(self, session_id):
        return deepcopy(self.snapshots.get(session_id))

    async def _event_headers(self, session_id, after_sequence, limit, *, kinds=None, run_id=None, descending=False):
        # Sequence is contiguous, so this is a slice, not a full-history scan/copy.
        stored_rows = self.event_rows.get(session_id, [])
        if kinds is None and run_id is None and not descending:
            return [event_header(e) for e in stored_rows[after_sequence:after_sequence + limit]]
        rows = (stored_rows[index] for index in (range(len(stored_rows) - 1, after_sequence - 1, -1)
                                         if descending else range(after_sequence, len(stored_rows))))
        return [event_header(e) for e in islice((e for e in rows
                if (kinds is None or e['type'] in kinds) and (run_id is None or e['run_id'] == run_id)), limit)]

    async def _conversation_ids(self, user_id):
        return [m['session_id'] for m in sorted(self.sessions.values(), key=lambda m: m['updated_at'], reverse=True)
                if m['user_id'] == user_id]

    async def _query_events(self, session_id, *, kinds=None, run_id=None, after_sequence=0,
                            offset=0, limit=None, descending=False, before_sequence=None):
        events = self.event_rows.get(session_id, [])
        end = len(events) if before_sequence is None else min(len(events), before_sequence - 1)
        indices = range(after_sequence, end)
        if descending:
            indices = reversed(indices)
        rows = (events[i] for i in indices)
        matching = (e for e in rows if (kinds is None or e['type'] in kinds)
                    and (run_id is None or e['run_id'] == run_id))
        return deepcopy(list(islice(matching, offset, offset + limit if limit is not None else None)))

    async def message_count(self, session_id, *, after=0, through=None, exclude_sender=None):
        return sum(1 for e in self.event_rows.get(session_id, [])
                   if e['type'] in ('user_utter', 'bot_utter') and e['sequence'] > after
                   and (through is None or e['sequence'] <= through)
                   and not (exclude_sender is not None and e['type'] == 'user_utter'
                            and (e['payload'].get('metadata') or {}).get('sender_id') == exclude_sender))

    async def unstarted_inputs(self, *, session_id=None, after=None, limit=100):
        """Bounded accepted direct work with no run_started fact; never resume tools."""
        def candidates():
            for sid, rows in self.event_rows.items():
                if session_id is not None and sid != session_id:
                    continue
                started = {e['payload'].get('input_event_id') for e in rows if e['type'] == 'run_started'}
                for event in rows:
                    if (event['type'] == 'user_utter' and (event['payload'].get('metadata') or {}).get('accepted')
                            and event['event_id'] not in started
                            and (after is None or (sid, event['sequence']) > tuple(after))):
                        yield {'session_id': sid, **event}
        return deepcopy(heapq.nsmallest(limit, candidates(), key=lambda e: (e['session_id'], e['sequence'])))
