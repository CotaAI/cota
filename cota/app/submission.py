"""Public receipt and message result of one admitted input."""
import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from cota.conversation import message_record
from cota.inputs import input_event_id

if TYPE_CHECKING:
    from cota.application import Application


def completion_receipt(receipt, status, error):
    """Overlay live pre-run failures without inventing persisted run facts."""
    if error and receipt.get('status') in ('recorded', 'queued', 'running'):
        return {**receipt, 'status': status, 'error': error}
    return receipt


@dataclass
class Submission:
    """An admitted input. Cancelling wait() does not cancel its execution.

    Use receipt() for a status check, wait_receipt() for the final receipt
    and wait() to include messages. Observers can deduplicate by future.
    """
    session_id: str
    message_id: str
    future: asyncio.Future
    duplicate: bool
    _application: 'Application' = field(repr=False)

    async def receipt(self):
        return await self._application.receipt(self.session_id, self.message_id)

    async def wait_receipt(self):
        """Wait for the outcome without retrieving the run's replies."""
        status, error = 'completed', None
        try:
            status = await asyncio.shield(self.future) or 'completed'
        except asyncio.CancelledError:
            if asyncio.current_task().cancelling():
                raise
            status, error = 'interrupted', 'execution_cancelled'
        except Exception:
            status, error = 'failed', 'execution_failed'
        receipt = await self.receipt()
        if receipt is None:
            # Pre-commit failures and queued cancellation have no durable facts.
            receipt = {'session_id': self.session_id, 'message_id': self.message_id,
                       'status': status, 'error': error}
        return completion_receipt(receipt, status, error)

    async def wait(self):
        receipt = await self.wait_receipt()
        store = self._application.store
        messages = []
        event = await store.event_by_id(self.session_id, input_event_id(self.message_id))
        if event is not None:
            messages.append(message_record(self.session_id, event))
        run_id = receipt.get('run_id')
        if run_id:
            cursor = 0
            while True:
                events = await store.utterances(self.session_id, run_id=run_id, after=cursor, limit=1000)
                messages.extend(message_record(self.session_id, e) for e in events if e['type'] == 'bot_utter')
                if len(events) < 1000:
                    break
                cursor = events[-1]['sequence']
        return {'receipt': receipt, 'messages': messages}
