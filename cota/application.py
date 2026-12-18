"""Trusted application API over the existing scheduler and durable event store.

Authentication and conversation membership belong to the caller. A session can
contain several users; its latest user identity is never an ownership rule.
"""
import asyncio
from contextlib import AsyncExitStack
import inspect
import logging
from dataclasses import replace
from pathlib import Path

from cota import conversation
from cota.app import routing
from cota.app.context import ContextRegistry
from cota.app.loader import setup_app
from cota.app.recovery import InputRecovery
from cota.app.submission import Submission, completion_receipt as completion_receipt
from cota.channels.events import InboundMessage
from cota.channels.runner import ChannelRunner
from cota.events import UserUtterEvent
from cota.events.utils.delegation import is_delegated_session
from cota.inputs import input_event_id, is_scheduled_session, message_id as normalize_message_id


class ApplicationUnavailable(RuntimeError):
    """Admission is closed because the application has not started or is stopping."""


def _identifier(name, value):
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise ValueError(f'{name} must be a nonempty string of at most 255 characters')
    if name == 'session_id' and is_delegated_session(value):
        raise ValueError('A delegated session belongs to execution inspection')
    return value


class Application:
    """One long-lived owner of an Agent, its scheduler and channel lifecycle.

    ``channels`` maps channel names to their configuration. Direct SDK use
    needs no channels; ``channel_limits`` optionally controls outbound delivery.
    """
    def __init__(self, agent, channels=None, concurrency=8, max_pending=256, *, channel_limits=None,
                 channel_registry=None):
        self.agent = agent
        path = getattr(agent, 'config_path', None)
        self.root = Path(path).resolve() if path else None
        self._resources = AsyncExitStack()
        self.context = ContextRegistry()
        dialogue = getattr(agent, 'dialogue', None) or {}
        mode = dialogue.get('mode', 'direct')
        if mode not in ('direct', 'group') or dialogue.get('response', 'passive') not in ('passive', 'proactive'):
            raise ValueError('dialogue requires mode=direct/group and response=passive/proactive')
        channels = {name: dict(settings) for name, settings in (channels or {}).items()}
        self.runner = ChannelRunner({'channels': channels or {}, 'channel_limits': channel_limits or {}},
                                    agent, message_handler=self._execute,
                                    concurrency=concurrency, max_pending=max_pending,
                                    channel_registry=channel_registry)
        self.store = self.runner.store
        self.agent.store = self.store
        self._started = False
        self._starting = False
        self._closed = False
        self._lifecycle_lock = asyncio.Lock()
        self._setup_task = None
        self._close_task = None
        self._recovery_task = None
        self._recovery = InputRecovery(self)
        self._channel_ready = asyncio.Event()
        from cota.group import GroupConversation
        self.group = GroupConversation(self, execute=self._execute_group)
        self.runner.message_receiver = self._receive_channel
        self.scheduled_runs = None
        if getattr(agent, 'scheduler_enabled', False) is True:
            from cota.executor.scheduler.application import ScheduledRuns
            self.scheduled_runs = ScheduledRuns(self, admit=self._admit)

    def on_close(self, callback):
        """Register a quick synchronous or async cleanup. Last registered runs first."""
        if self._closed and not self._starting:
            raise RuntimeError('Application is closed')
        if not callable(callback):
            raise TypeError('on_close needs a callable')

        async def release():
            try:
                async with asyncio.timeout(self.runner.shutdown_timeout):
                    result = callback()
                    if inspect.isawaitable(result):
                        await result
            except (Exception, asyncio.CancelledError):
                logging.getLogger(__name__).exception('Bot application cleanup failed')

        self._resources.push_async_callback(release)

    async def _receive_channel(self, inbound):
        # A listener may deliver immediately after its own start() returns,
        # while other adapters are still starting. Never lose that first input.
        if self._closed or (not self._starting and not self._started):
            raise ApplicationUnavailable('Application is not accepting messages')
        await self._channel_ready.wait()
        return await self.submit_message(inbound)

    def prepare_channels(self):
        """Prepare adapters for optional HTTP mounting before start()."""
        if self._closed:
            raise RuntimeError('Application is closed')
        return self.runner.prepare_channels()

    async def start(self, configure=None):
        if self._setup_task is asyncio.current_task():
            raise RuntimeError('setup cannot restart its Application')
        try:
            async with self._lifecycle_lock:
                if self._closed:
                    raise RuntimeError('A closed application cannot be restarted')
                if self._started:
                    return self
                self._starting = True
                try:
                    if self.scheduled_runs:
                        await self.scheduled_runs.start(ready=self._channel_ready)
                    if getattr(self.agent, '_application_owner', None) is not None:
                        raise RuntimeError('Agent already belongs to a running Application')
                    self.agent._application_owner = self
                    await self.agent.async_setup()
                    if self.root is not None and not self._closed and (self.root / 'app/main.py').exists():
                        self._setup_task = asyncio.create_task(setup_app(self))
                        try:
                            await self._setup_task
                        finally:
                            self._setup_task = None
                    self.context.freeze()
                    if self._closed:
                        raise RuntimeError('Application closed during startup')
                    await self.runner.start(configure=configure)
                finally:
                    self._starting = False
                if self._closed:
                    raise RuntimeError('Application closed during startup')
                self._started = True
                self._channel_ready.set()
                self._recovery_task = asyncio.create_task(self._recover_unstarted())
        except BaseException:
            # Teardown owns its lifetime even if startup's caller is cancelled
            # again while cleaning up partially initialized channels.
            await self.close()
            raise
        return self

    async def close(self):
        if self._setup_task is asyncio.current_task():
            raise RuntimeError('setup cannot close its Application')
        # Mark admission closed before the first await. All callers share one
        # retained task; cancelling a waiter cannot abandon channel cleanup.
        self._closed = True
        self._channel_ready.set()  # Release listeners on partial startup failure.
        if self._close_task is None:
            if self._setup_task is not None:
                self._setup_task.cancel()
            self._close_task = asyncio.create_task(self._teardown())
        await asyncio.shield(self._close_task)

    async def _teardown(self):
        async with self._lifecycle_lock:
            if self.scheduled_runs:
                await self.scheduled_runs.stop(self._drain)
            else:
                await self._drain()

    async def _drain(self):
        try:
            if self._recovery_task is not None:
                self._recovery_task.cancel()
                await asyncio.gather(self._recovery_task, return_exceptions=True)
            await self.group.close()
            await self.runner.stop(graceful=self._started)
        finally:
            try:
                await self.group.drain()
            finally:
                self.context.close()
                await self._resources.aclose()
                # A competing Application must never close the active owner's clients.
                if getattr(self.agent, '_application_owner', None) in (None, self):
                    try:
                        await self.agent.cleanup()
                    finally:
                        self.agent._application_owner = None

    async def __aenter__(self):
        return await self.start()

    async def __aexit__(self, exc_type, exc_value, traceback):
        await self.close()

    @property
    def accepting_messages(self):
        return self._started and not self._closed and self.runner.running

    async def submit(self, *, user_id, session_id, text='', message_id=None, mentioned=False, sender_name=None, reply_to=None,
                     attachments=None, context=None):
        _identifier('user_id', user_id)
        _identifier('session_id', session_id)
        return await self.submit_message(InboundMessage(
            channel='application', sender_id=user_id, chat_id=session_id, content=text,
            session_key_override=session_id, message_id=message_id, mentioned=mentioned,
            sender_name=sender_name, reply_to=reply_to, context=context, attachments=[] if attachments is None else attachments))

    async def submit_message(self, inbound, on_input=None, on_reply=None):
        if not isinstance(inbound, InboundMessage):
            raise TypeError('inbound must be an InboundMessage')
        _identifier('user_id', inbound.sender_id)
        _identifier('session_id', inbound.session_key)
        if is_scheduled_session(inbound.session_key):
            raise ValueError('A scheduled session belongs to the scheduler')
        normalize_message_id(inbound.message_id)
        if (not isinstance(inbound.content, str) or len(inbound.content) > 32768
                or not inbound.content.strip() and not inbound.attachments):
            raise ValueError('Provide text (up to 32768 characters) or attachments')
        if inbound.attachments:
            references = await asyncio.to_thread(self.agent.files.references, inbound.session_key,
                                                  [item['id'] for item in inbound.attachments])
            if references != inbound.attachments:
                raise ValueError('Attachment references do not match stored files')
        if not self.accepting_messages:
            raise ApplicationUnavailable('Application is not accepting messages')
        mode = (getattr(self.agent, 'dialogue', None) or {}).get('mode', 'direct')
        if inbound.conversation_type is not None and inbound.conversation_type != mode:
            raise ValueError('Inbound conversation type does not match dialogue.mode')
        inbound = replace(inbound, conversation_type=mode)
        if mode == 'group':
            return await self.group.receive(inbound, on_input, on_reply)
        return await self._admit(inbound, on_input, on_reply)

    async def _admit(self, inbound, on_input=None, on_reply=None, *, schedule=None):
        from cota.group import validate_session_mode

        async def execute(message):
            if schedule is not None:
                processor = routing.scheduled_processor(self, schedule.get('route'))
                return await processor.handle_recorded_message(message, isolated=True)
            return await self._execute(message, on_reply=on_reply)

        async def record():
            await validate_session_mode(self.store, inbound.session_key, 'direct')
            metadata = {'sender': 'user', 'sender_id': inbound.sender_id,
                        **routing.input_route(self.runner, inbound),
                        'media': inbound.media, 'channel_metadata': inbound.metadata,
                        'received_at': inbound.timestamp.isoformat(),
                        'message_id': inbound.message_id, 'accepted': True,
                        **({'schedule': schedule} if schedule is not None else {})}
            event = UserUtterEvent(event_id=input_event_id(inbound.message_id),
                                   text=inbound.content, metadata=metadata, attachments=inbound.attachments, context=inbound.context)
            committed = await self.store.append_conversation_event(inbound.session_key, event, agent=self.agent)
            if on_input is not None:
                try:
                    await on_input(committed)
                except Exception:
                    pass  # publication failure cannot revoke accepted input

        async with self._recovery.session_lock(inbound.session_key):
            previous, existing = await self.store.check_input(inbound)
            if schedule is None and (previous is None or (previous['status'] == 'recorded' and existing is None)):
                await self._recovery.before_input(inbound.session_key, exclude=inbound.message_id)
            future = await self.runner.submit(inbound, handler=execute, recorded=True,
                                               prepare=record if previous is None else None)
            return Submission(inbound.session_key, inbound.message_id, future, previous is not None, self)

    async def _recover_unstarted(self, *, session_id=None):
        await self._recovery.startup(session_id=session_id)

    def _processor(self, inbound, on_input=None, on_reply=None, *, scope=None):
        return routing.processor_for(self, inbound, on_input, on_reply, scope=scope)

    async def _execute(self, inbound, on_input=None, on_reply=None):
        inbound, scope = await routing.reply_origin(self.store, inbound)
        processor = self._processor(inbound, on_input, on_reply, scope=scope)
        return await processor.handle_recorded_message(inbound)

    async def _execute_group(self, inbound, reason, on_reply, *, expected_sequence=None, canonical=None):
        inbound, scope = await routing.reply_origin(self.store, inbound)
        processor = self._processor(inbound, on_reply=on_reply, scope=scope)
        return await processor.handle_group_message(inbound, reason=reason, expected_sequence=expected_sequence,
                                                    canonical=canonical)

    async def delivery_status(self, session_id, event_id):
        """Trusted transport receipt; delivered means provider accepted, not read."""
        _identifier('session_id', session_id)
        _identifier('event_id', event_id)
        return await self.store.delivery(session_id, event_id)

    async def retry_delivery(self, session_id, event_id):
        """Retry a failed saved reply. Never rerun its input/model/tools."""
        _identifier('session_id', session_id)
        _identifier('event_id', event_id)
        return await self.store.retry_delivery(session_id, event_id)

    async def receipt(self, session_id, message_id):
        _identifier('session_id', session_id)
        _identifier('message_id', message_id)
        receipt = await self.store.input_receipt(session_id, message_id)
        if receipt and receipt.get('error'):
            receipt = {**receipt, 'error': ('execution_cancelled' if receipt['status'] == 'interrupted'
                                          else 'execution_failed')}
        return receipt

    async def history(self, session_id, after=0, limit=100, until=None):
        _identifier('session_id', session_id)
        if (type(after) is not int or after < 0 or type(limit) is not int or not 1 <= limit <= 500
                or (until is not None and (type(until) is not int or until < 0))):
            raise ValueError('Invalid history cursor or limit')
        return await conversation.history(self.store, session_id, after, limit, until)

    async def message_page(self, session_id, before=None, limit=50):
        """Recent public messages, or older messages before an exclusive cursor."""
        _identifier('session_id', session_id)
        if (type(limit) is not int or not 1 <= limit <= 500 or
                (before is not None and (type(before) is not int or before < 0))):
            raise ValueError('Invalid history cursor or limit')
        return await conversation.message_page(self.store, session_id, before, limit)

    async def conversation_summary(self, session_id, after=0, exclude_sender=None):
        """Public preview and unread message count; caller owns access/read state."""
        _identifier('session_id', session_id)
        if type(after) is not int or after < 0:
            raise ValueError('Invalid history cursor')
        if exclude_sender is not None:
            _identifier('exclude_sender', exclude_sender)
        return await conversation.summary(self.store, session_id, after, exclude_sender)
