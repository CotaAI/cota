"""Prepare a single turn for Pi and bind delivery to committed replies.

Standalone input is persisted under the session lock. Application turns start
from an accepted input and merge checkpoints without blocking later arrivals.
"""

import asyncio
import logging
from typing import Optional, Text, Callable, Any, TYPE_CHECKING

from cota.channels.events import InboundMessage, OutboundMessage
from cota.channels.queue import MessageBus
from cota.message import Message
from cota.store import ExecutionSuperseded, Store
from cota.dst import DST
from cota.events import UserUtterEvent
from cota.events.utils.delegation import is_delegated_session
from cota.inputs import input_event_id, is_scheduled_session

if TYPE_CHECKING:
    from cota.agent import Agent

logger = logging.getLogger(__name__)


def _user_event(message):
    """Preserve the distinct metadata of Message and channel inputs."""
    if isinstance(message, InboundMessage):
        metadata = {
            'sender': 'user', 'channel': message.channel, 'chat_id': message.chat_id,
            'media': message.media, 'channel_metadata': message.metadata,
            'received_at': message.timestamp.isoformat(),
        }
        text, context = message.content, message.context
    else:
        metadata = {
            'sender': message.sender or 'user', 'receiver': message.receiver or 'bot',
            'receiver_id': message.receiver_id or 'default_bot', 'execute': message.receiver == 'bot',
            'channel_metadata': message.metadata or {}, 'media': (message.metadata or {}).get('media', []),
        }
        text, context = message.text, None
    return UserUtterEvent(
        event_id=input_event_id(message.message_id), text=text or '',
        metadata={**metadata, 'sender_id': message.sender_id, 'message_id': message.message_id},
        attachments=getattr(message, 'attachments', []), context=context)


class Processor:
    def __init__(
        self,
        agent: "Agent",
        store: Store,
        message_bus: Optional[MessageBus] = None,
        sanitize_errors: bool = False,
        *, channel_lookup=None, app_context=None,
    ):
        self.agent = agent
        self.store = store
        self.dst = None
        self.message_bus = message_bus
        self.channel_lookup = channel_lookup
        self.app_context = app_context
        self.sanitize_errors = sanitize_errors
        self._channel_callback: Optional[Callable] = None
        self._input_callback: Optional[Callable] = None
        self._stream_callback: Optional[Callable] = None
        self._turn_lock = asyncio.Lock()
        self._delivery_target = None

    def set_delivery_target(self, target):
        """Bind a trusted transport target for atomic reply/outbox checkpoints."""
        from cota.store.delivery import validate_target
        self._delivery_target = validate_target(target)

    def set_message_bus(self, bus: MessageBus) -> None:
        """Bind the output bus for channel messages."""
        self.message_bus = bus

    def set_channel_callback(self, callback: Callable) -> None:
        """Set the channel callback for sending responses"""
        self._channel_callback = callback

    def set_stream_callback(self, callback: Callable) -> None:
        """Observe transient previews independently of durable reply delivery."""
        self._stream_callback = callback

    def set_input_callback(self, callback: Callable) -> None:
        """Observe the current inbound user event after its durable commit."""
        self._input_callback = callback

    def _validate_direct(self, session_id):
        if self.agent.dialogue.get('mode', 'direct') == 'group':
            raise ValueError('Group messages require Application.submit_message')
        if is_delegated_session(session_id):
            raise ValueError('A delegated session belongs to execution inspection')
        if is_scheduled_session(session_id):
            raise ValueError('A scheduled session belongs to the scheduler')

    async def handle_message(self, message: Message, channel: Optional[Any] = None):
        """Accept a standalone Message, including observations addressed to other users."""
        return await self._handle_input(message.session_id, message, channel)

    async def handle_inbound_message(self, inbound: InboundMessage):
        """Accept a standalone channel message that has not been saved by Application."""
        return await self._handle_input(inbound.session_key, inbound)

    async def _handle_input(self, session_id, message, channel=None):
        self._validate_direct(session_id)
        async with self._turn_lock, self.store.session_lock(session_id):
            receipt, _ = await self.store.check_input(message, durable_only=True)
            if receipt is not None:
                self.dst = await self.get_tracker(session_id)
                return receipt['status']
            if self.agent.dialogue.get('use_proxy_user') is True:
                raise ValueError('proxy simulation is not supported for identified input execution')
            self.store.start_input(message)
            try:
                self.dst = await self._get_input_tracker(session_id)
                await self._load_user_context(message.sender_id)
                event = _user_event(message)
                self.dst.append_event(event)
                await self.save_tracker(self.dst)
                await self._publish_input(message.message_id)
                if isinstance(message, InboundMessage):
                    runtime = await self._create_runtime(
                        session_id, sanitize_errors=self.sanitize_errors or message.channel == 'web')
                    runtime.input_event_id = event.event_id
                    self._bind_inbound_reply(runtime, message)
                    await self._run_runtime(runtime, trigger_id=event.event_id)
                elif message.receiver == 'bot':
                    await self._handle_bot_turn(session_id, channel)
            finally:
                self.store.finish_input(message, processor=True)
            receipt = await self.store.input_receipt(session_id, message.message_id)
            return receipt['status'] if receipt else None

    async def handle_recorded_message(self, inbound, *, isolated=False):
        """Execute an accepted direct input. Scheduled reports omit personal memory."""
        async with self._turn_lock:
            canonical = await self._get_input_tracker(inbound.session_key)
            return await self._run_recorded(canonical, inbound, isolated=isolated)

    async def handle_group_message(self, inbound, *, reason, expected_sequence=None, canonical=None):
        """Skip optional participation if a newer conversation fact arrived."""
        async with self._turn_lock:
            if canonical is None:
                canonical = await self.get_tracker(inbound.session_key)
            elif canonical.session_id != inbound.session_key:
                raise ValueError('Group execution requires the triggering conversation')
            if expected_sequence is not None and len(canonical.events) != expected_sequence:
                return 'recorded'
            try:
                return await self._run_recorded(
                    canonical, inbound, isolated=True, group={'mode': 'group', 'reason': reason},
                    expected_sequence=expected_sequence)
            except ExecutionSuperseded:
                return 'recorded'  # Lost the race to commit run_started. No tools ran.

    async def _run_recorded(self, canonical, inbound, *, isolated, group=None, expected_sequence=None):
        from cota.group import execution_view
        trigger_id = input_event_id(inbound.message_id)
        self.dst, cutoff, context_id = execution_view(canonical, trigger_id)
        if isolated:
            self.dst.update_user(None, {})
        else:
            await self._load_user_context(inbound.sender_id)

        async def checkpoint(tracker):
            # Only the first commit checks the proactive trigger. Later inputs
            # remain in the journal without changing this turn's context.
            nonlocal expected_sequence, canonical
            base, canonical = canonical, None
            await self.store.save_execution(tracker, delivery_target=self._delivery_target,
                                            expected_sequence=expected_sequence, base=base if group else None)
            expected_sequence = None

        runtime = await self._create_runtime(inbound.session_key, sanitize_errors=True, checkpoint=checkpoint)
        runtime.group_trigger = {'input_event_id': trigger_id, 'context_through': cutoff,
                                 'context_input_id': context_id, **(group or {})}
        if group:
            # A quiet Bot may be mentioned only after many windows of chatter.
            # Persist the actual cut so replay never depends on today's limits.
            omitted = self.dst.group_history_omitted(trigger_id, max_messages=64, max_chars=16000)
            if omitted:
                runtime.group_trigger['group_history_omitted'] = omitted
        self._bind_inbound_reply(runtime, inbound)
        await self._run_runtime(runtime, trigger_id=trigger_id)
        return self.dst.execution.get('status', 'recorded')

    def _bind_inbound_reply(self, runtime, inbound):
        if self._delivery_target is not None:
            # The dispatcher owns committed replies for this transport.
            runtime.set_channel_callback(None)
        elif self._channel_callback:
            runtime.set_channel_callback(self._channel_callback)
        elif self.message_bus:
            async def reply(message):
                if not isinstance(message, dict):
                    message = {'text': str(message)}
                event_id = message.get('event_id')
                chat_id = self.dst.send_message_chat_id(event_id) or inbound.chat_id
                metadata = dict(message.get('metadata', {}))
                if message.get('request_id'):
                    metadata['request_id'] = message['request_id']
                await self.message_bus.publish_outbound(OutboundMessage(
                    channel=inbound.channel, chat_id=chat_id, content=message.get('text', ''),
                    event_id=event_id, sequence=message.get('sequence'),
                    session_id=inbound.session_key, attachments=message.get('attachments', []),
                    metadata=metadata))
            runtime.set_channel_callback(reply)

    async def _get_input_tracker(self, session_id):
        tracker = await self.get_tracker(session_id)
        await self.store.recover_interrupted_run(tracker)
        return tracker

    async def _publish_input(self, message_id):
        if self._input_callback is not None:
            try:
                await self._input_callback(self.dst.latest_user_event.as_dict())
            except Exception:
                # Notifications cannot revoke a durable input or stop its run.
                logger.exception("Committed input publication failed: %s", message_id)

    async def _load_user_context(self, user_id):
        """Refresh trusted identity and memory without blocking the event loop."""
        memory = self.agent.user_memory
        context = await memory.aget_all(user_id) if user_id and memory is not None else {}
        self.dst.update_user(user_id, context)

    async def _create_runtime(self, session_id: str, *, sanitize_errors=None, checkpoint=None):
        """Create the Pi-backed session coordinator."""
        from cota.runtime.pi_runtime import PiAgentRuntime

        dialogue = self.agent.dialogue

        runtime = PiAgentRuntime(
            agent=self.agent,
            dst=self.dst,
            session_id=session_id,
            prompt=dialogue.get("prompt") or None,
            llm=dialogue.get("llm"),
            max_iterations=dialogue.get("max_iterations", 30),
            checkpoint=checkpoint or self.save_tracker,
            store=self.store,
            channel_lookup=self.channel_lookup,
            app_context=self.app_context,
            sanitize_errors=self.sanitize_errors if sanitize_errors is None else sanitize_errors,
        )

        if self._stream_callback is not None:
            runtime.set_stream_callback(self._stream_callback)
        return runtime

    async def handle_session(self, session_id: Text, channel: Optional[Any] = None):
        self._validate_direct(session_id)
        async with self._turn_lock, self.store.session_lock(session_id):
            self.dst = await self.get_tracker(session_id)
            await self._handle_bot_turn(session_id, channel)
            if not self.dst.revision:
                # Preserve the empty-session contract when Pi has no input to run.
                await self.save_tracker(self.dst)

    async def _handle_bot_turn(
        self, session_id: Text, channel: Optional[Any] = None
    ):
        """Run PiAgentRuntime single loop."""
        runtime = await self._create_runtime(session_id)

        if channel:
            runtime.channel_lookup = lambda _name: channel
            if getattr(channel, 'supports_streaming', False):
                async def stream_cb(frame):
                    if frame.get('session_id') == session_id:
                        await channel.send_stream(session_id, frame)
                runtime.set_stream_callback(stream_cb)
            async def channel_cb(msg):
                event_id = msg.get('event_id') if isinstance(msg, dict) else None
                await channel.send_response(self.dst.send_message_chat_id(event_id) or session_id, msg)
            runtime.set_channel_callback(channel_cb)
        elif self._channel_callback:
            runtime.set_channel_callback(self._channel_callback)

        await self._run_runtime(runtime)

    async def _run_runtime(self, runtime, *, trigger_id=None):
        """The runtime commits run_finished. Only a local error reply needs another write."""
        from cota.runtime.pi_bridge import PiExecutionError, PiBridgeError
        from cota.events import BotUtterEvent
        try:
            await runtime.run()
        except (PiExecutionError, PiBridgeError, TimeoutError) as error:
            # The engine checkpoint remains failed; presenting an error must not
            # mark the task completed or automatically replay its side effects.
            if runtime.checkpoint_failed:
                raise
            timed_out = isinstance(error, TimeoutError) or getattr(error, 'error_type', None) == 'TimeoutError'
            text = ('本轮处理超时，已停止。当前进度已记录，您可以在本会话中继续。'
                    if timed_out else
                    '抱歉，处理时遇到错误，请稍后重试。'
                    if self.sanitize_errors or runtime.sanitize_errors
                    else f'抱歉，处理时遇到错误：{error}')
            if isinstance(error, PiExecutionError) and error.phase == 'compaction':
                text = '上下文压缩未完成，本轮已停止。已保存的结果会保留；请处理问题后在本会话中继续。'
            elif isinstance(error, PiBridgeError):
                text = '执行连接已中断，本轮已停止。请查看日志或 Debug 确认原因，再在本会话中继续。'
            # Legacy turns start from the latest input. Recorded turns supply
            # their trigger explicitly, including for failures before run_started.
            if trigger_id is None and (latest := self.dst.latest_user_event) is not None:
                trigger_id = latest.event_id
            source = 'runtime_timeout' if timed_out else 'runtime_error'
            metadata = self.dst.reply_metadata(source, input_event_id=trigger_id)
            self.dst.append_event(BotUtterEvent(text=text, metadata=metadata))
            await runtime.checkpoint()

    async def get_tracker(
        self,
        session_id: Text,
        user_id: Optional[Text] = None,
    ) -> DST:
        tracker = await self.store.load(session_id, agent=self.agent)
        if tracker is None:
            tracker = DST(
                session_id=session_id,
                agent=self.agent,
                user_id=user_id,
            )
        else:
            if user_id and not tracker.user_id:
                tracker.user_id = user_id

        return tracker

    async def save_tracker(self, tracker: DST) -> None:
        if self._delivery_target is not None:
            await self.store.save(tracker, delivery_target=self._delivery_target)
        else:
            await self.store.save(tracker)
