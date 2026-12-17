"""Recover accepted direct inputs that have no run_started event."""
import asyncio
import logging
from weakref import WeakValueDictionary

from cota.inputs import is_scheduled_session

from .routing import recorded_inbound


class InputRecovery:
    def __init__(self, app):
        self.app = app
        self.runner = app.runner
        self._locks = WeakValueDictionary()

    def session_lock(self, session_id):
        """Serialize startup recovery with new submissions for this session."""
        lock = self._locks.get(session_id)
        if lock is None:
            lock = self._locks[session_id] = asyncio.Lock()
        return lock

    async def before_input(self, session_id, exclude=None):
        """Queue older work first. Caller holds the same session lock as startup."""
        after = None
        while True:
            events = await self.app.store.unstarted_inputs(
                session_id=session_id, after=after, limit=self.runner.max_pending)
            for event in events:
                if event['payload']['metadata']['message_id'] == exclude:
                    return
                await self.runner.submit(recorded_inbound(event), recorded=True)
            if len(events) < self.runner.max_pending:
                return
            after = (session_id, events[-1]['sequence'])

    async def startup(self, *, session_id=None):
        """One bounded startup sweep. Started runs always require reconciliation."""
        from cota.runtime.pi_runtime import RunInProgress
        if (getattr(self.app.agent, 'dialogue', None) or {}).get('mode', 'direct') != 'direct':
            return
        after = None
        try:
            while self.app.accepting_messages:
                events = await self.app.store.unstarted_inputs(
                    session_id=session_id, after=after, limit=min(100, self.runner.max_pending))
                if not events:
                    return
                for event in events:
                    sid = event['session_id']
                    after = (sid, event['sequence'])
                    if is_scheduled_session(sid):
                        continue  # Its scheduler owns recovery and the frozen delivery route.
                    lock = self.session_lock(sid)
                    while self.app.accepting_messages:
                        try:
                            async with lock:
                                await self.runner.submit(recorded_inbound(event), recorded=True)
                            break
                        except asyncio.QueueFull:
                            await self.runner.wait_for_capacity()
                        except RunInProgress:
                            break  # orphaned run may have performed effects; never replay it
        except asyncio.CancelledError:
            raise
        except Exception:
            logging.getLogger(__name__).exception('Unstarted input recovery stopped')
