"""Admit a timed occurrence as one isolated Application turn. Pi still owns the run."""
import asyncio
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from cota.channels.events import InboundMessage
from cota.conversation import message_record
from cota.delivery_store import validate_target

from .backend import BotScheduler


class ScheduledRuns:
    def __init__(self, application):
        self.app = application
        self.backend = BotScheduler(Path(application.agent.config_path) / '.cota' / 'schedules.sqlite3',
                                    self.dispatch)

    async def start(self):
        await self.backend.start(ready=self.app._channel_ready)
        self.app.agent.scheduler = self

    async def stop(self, drain):
        try:
            await self.backend.stop(before_release=drain)
        finally:
            agent = self.app.agent
            if getattr(agent, 'scheduler', None) is self:
                agent.scheduler = None

    def route(self, channel, chat_id, metadata):
        adapter = self.app.runner.get_channel(channel)
        if not getattr(adapter, 'durable_delivery', False):
            return None
        target = validate_target({'channel': channel, 'scope': adapter.delivery_scope, 'chat_id': chat_id})
        thread = metadata.get('thread_id')
        if thread is not None:
            if not isinstance(thread, str) or not thread.strip() or len(thread) > 255:
                return None  # Never silently turn a thread notification into a room-wide send.
            target['thread_id'] = thread
        return target

    async def dispatch(self, job, occurrence):
        app = self.app
        if not app.accepting_messages:
            return {'status': 'retry'}
        sid, oid = occurrence['session_id'], occurrence['id']
        delivery = 'outbox' if job['route'] else 'disabled'
        receipt = await app.receipt(sid, oid)
        if occurrence['recovering'] and receipt is None and not app.store.durable_inputs:
            return {'status': 'interrupted', 'error': 'execution_state_unknown'}
        if receipt is None or receipt['status'] == 'recorded':
            tz = ZoneInfo(job['schedule'].get('tz') or 'UTC')
            when = datetime.fromtimestamp(occurrence['scheduled_at'], tz).isoformat()
            message = InboundMessage('application', job['owner'], sid, f"{job['text']}\n\n计划执行时间：{when}",
                                     message_id=oid, session_key_override=sid, conversation_type='direct')
            provenance = {'job_id': job['id'], 'origin_session': job['origin_session'],
                          'scheduled_at': occurrence['scheduled_at'], **({'route': job['route']} if job['route'] else {})}
            try:
                submission = await app._admit(message, schedule=provenance)
            except asyncio.QueueFull:
                return {'status': 'retry'}  # No run admitted. Keep this same occurrence and input ID.
            receipt = await submission._completion()
        return {'status': receipt['status'], 'run_id': receipt.get('run_id'), 'error': receipt.get('error'),
                'delivery': delivery}

    async def manage(self, action, **kwargs):
        """Management is scoped by the caller; fetch live receipts only on history queries."""
        result = self.backend.manage(action, **kwargs)
        if action != 'history':
            return result
        for i, item in enumerate(result['occurrences']):
            if item.get('delivery') == 'outbox':
                item['delivery'] = await self.app.store.delivery_summary(item['session_id'])
            if i < 3 and item.get('run_id'):
                reply = await self.app.store._query_events(item['session_id'], run_id=item['run_id'],
                    kinds=('bot_utter',), descending=True, limit=1)
                if reply:
                    item['reply_preview'] = message_record(item['session_id'], reply[0])['text'][:500]
        return result
