"""Volatile input claims and receipts derived from durable input/run events."""
import asyncio
from copy import deepcopy

from cota.inputs import InputConflict, canonical_input, event_input, input_event_id, input_key


class InputAdmissionMixin:
    """Store operations scoped to (session_id, message_id)."""

    def input_admission_lock(self, session_id):
        lock = self._input_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._input_locks[session_id] = lock
        return lock

    async def _input_event(self, session_id, message_id):
        event = await self.event_by_id(session_id, input_event_id(message_id))
        if event is not None and (event['type'] != 'user_utter' or
                (event['payload'].get('metadata') or {}).get('message_id') != message_id):
            raise InputConflict('message_id does not match its committed input event')
        return event

    async def check_input(self, message, *, durable_only=False):
        """Validate identity, returning (receipt, live future) for existing input."""
        key = input_key(message)
        canonical = canonical_input(message)
        pending = self._inputs.get(key)
        if pending is not None and pending['canonical'] != canonical:
            raise InputConflict('message_id already identifies different input')
        event = await self._input_event(*key)
        if event is not None:
            if event_input(event) != canonical:
                raise InputConflict('message_id already identifies different input')
            return await self._input_receipt(*key, event), pending.get('future') if pending else None
        if pending is not None and not durable_only:
            return deepcopy(pending['receipt']), pending.get('future')
        return None, None

    def claim_input(self, message, future=None):
        key = input_key(message)
        self._inputs[key] = {'canonical': canonical_input(message), 'future': future,
                            'receipt': {'session_id': key[0], 'message_id': key[1],
                                        'status': 'queued', 'error': None}}

    def start_input(self, message):
        key = input_key(message)
        if key not in self._inputs:
            self.claim_input(message)
        self._inputs[key]['receipt']['status'] = 'running'

    def finish_input(self, message, *, processor=False):
        key = input_key(message)
        pending = self._inputs.get(key)
        if pending is not None and (not processor or pending['future'] is None):
            self._inputs.pop(key)

    async def ensure_input_admissible(self, session_id):
        """Reject unowned unfinished runs before admitting a new input."""
        runs = await self._query_events(session_id, kinds=('run_started',), descending=True, limit=1)
        if not runs:
            return
        run = runs[0]
        finished = await self._query_events(session_id, run_id=run['run_id'],
                                            kinds=('run_finished',), limit=1)
        if finished:
            return
        if any(sid == session_id and pending['receipt']['status'] == 'running' and
               input_event_id(mid) == run['payload'].get('input_event_id')
               for (sid, mid), pending in self._inputs.items()):
            return
        dst = await self.load(session_id)
        await self.recover_interrupted_run(dst)

    async def input_receipt(self, session_id, message_id):
        """Current input status from live admission or immutable user/run facts.

        Application inputs are durable before admission returns. Accepted inputs
        without a run are recorded and can be dispatched after restart. Started
        runs without a live executor or terminal fact are interrupted; merely
        looking up a receipt never resumes execution.
        """
        event = await self._input_event(session_id, message_id)
        if event is None and (session_id, message_id) not in self._inputs:
            # A commit may finish and drop its volatile claim while the first
            # SQL read is in flight. Re-read after observing that handoff.
            event = await self._input_event(session_id, message_id)
        return await self._input_receipt(session_id, message_id, event)

    async def _input_receipt(self, session_id, message_id, event):
        pending = self._inputs.get((session_id, message_id))
        if event is None:
            return deepcopy(pending['receipt']) if pending else None
        metadata = event['payload'].get('metadata') or {}
        status = 'recorded' if metadata.get('mode') == 'group' or metadata.get('accepted') else 'interrupted'
        receipt = {'session_id': session_id, 'message_id': message_id,
                   'status': pending['receipt']['status'] if pending else status,
                   'error': None, 'input_event_id': event['event_id']}
        if metadata.get('execute') is False:
            receipt['status'] = 'completed'
            return receipt
        cursor = event['sequence']
        while True:
            runs = await self._query_events(session_id, kinds=('run_started',),
                                            after_sequence=cursor, limit=100)
            for run in runs:
                if run['payload'].get('input_event_id') != event['event_id']:
                    continue
                receipt['run_id'] = run['run_id']
                if pending is None:
                    receipt['status'] = 'interrupted'
                finished = await self._query_events(session_id, run_id=run['run_id'],
                                                    kinds=('run_finished',), descending=True, limit=1)
                if finished:
                    receipt['status'] = finished[0]['payload']['status']
                    receipt['error'] = finished[0]['payload'].get('error') or finished[0]['payload'].get('error_type')
                return receipt
            if len(runs) < 100:
                return receipt
            cursor = runs[-1]['sequence']
