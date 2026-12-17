"""Cota orchestration around Pi Core, with no Python model/tool execution loop.

DST owns business state and the execution checkpoint. Store commits each durable
artifact before the worker proceeds. Policy and Knowledge are on-demand tools;
environment authorization and backend operations enforce native tool access.
"""
import asyncio
from contextlib import nullcontext
import logging
import shutil
import sys
from uuid import uuid4

from cota.events import Event, EventType, BotUtterEvent
from cota.constant import DEFAULT_AGENT_LOOP_PROMPT, DEFAULT_DIALOGUE_MAX_TOKENS
from .pi_bridge import PiBridge, PiExecutionError, PiModelError
from .pi_context import TurnContext
from .pi_requests import ModelCallError, PiRequests
from .pi_trace import PiTraceRecorder
from .pi_tools import TurnTools
from cota.llm.observation import model_trace

logger = logging.getLogger(__name__)


def validate_runtime_selection(dialogue):
    engine = (dialogue or {}).get('runtime', 'pi')
    if engine == 'legacy':
        raise ValueError('dialogue.runtime=legacy was removed; set dialogue.runtime to pi or omit it.')
    if engine != 'pi':
        raise ValueError(f'Unknown dialogue.runtime: {engine}')


class RunInProgress(RuntimeError):
    """A running execution cannot be presumed abandoned from persisted state alone."""


class PiAgentRuntime:
    """Cota's per-turn coordinator. Pi Core owns the only model/tool loop."""

    def __init__(self, agent, dst, session_id, prompt=None, llm=None,
                 max_iterations=15, *, checkpoint=None, store=None, sanitize_errors=False,
                 delegation=None, timeout=None, channel_lookup=None, app_context=None):
        validate_runtime_selection(agent.dialogue)
        self.agent = agent
        self.dst = dst
        self.session_id = session_id
        self.prompt = prompt or DEFAULT_AGENT_LOOP_PROMPT
        self.max_iterations = max_iterations
        # Transport-managed error presentation and optional Python adapter
        # bindings are separate from the deployment's tool environment.
        self.sanitize_errors = bool(sanitize_errors)
        self._delegation = delegation
        self._group = agent.dialogue.get('mode', 'direct') == 'group'
        self.group_trigger = None
        self.input_event_id = None
        self.channel_lookup = channel_lookup
        self._tools = TurnTools(agent, dst, session_id, delegated=delegation is not None, app_context=app_context)
        self._store = store
        self._channel_callback = None
        self._publication_cursor = len(dst.events)
        diagnostic_store = store or getattr(agent, 'store', None)
        if diagnostic_store is None:
            owner = getattr(checkpoint, '__self__', None)
            diagnostic_store = owner if hasattr(owner, 'debug_enabled') else None
        self._trace = PiTraceRecorder(dst, store=diagnostic_store)
        from cota.store import Store
        self._execution_store = diagnostic_store if isinstance(diagnostic_store, Store) else None
        self._checkpoint_callback = checkpoint
        self._checkpoint_failed = False
        self.checkpoint_cancelled = False
        self._context = TurnContext(agent, dst, llm, self._tools)
        self._requests = PiRequests(
            self._context, self._trace, checkpoint=self.checkpoint,
            checkpoint_failed=lambda: self.checkpoint_failed,
            delegation_store=self._execution_store if checkpoint is not None else None,
        )
        runtime_timeout = self.agent.dialogue.get('run_timeout_seconds', 300)
        self._bridge = PiBridge(
            node=self.agent.dialogue.get('pi_node'),
            timeout=min(runtime_timeout, timeout) if timeout is not None else runtime_timeout,
        )

    @property
    def llm(self):
        return self._context.llm

    @llm.setter
    def llm(self, name):
        self._context.llm = name

    def set_channel_callback(self, callback):
        self._channel_callback = callback

    def set_stream_callback(self, callback):
        """Bind an optional, ephemeral preview sink; never a durable delivery."""
        self._requests.stream_callback = callback

    def _finish_at_limit(self):
        logger.warning('Pi reached the iteration limit (%s)', self.max_iterations)
        self.dst.append_event(BotUtterEvent(
            text=f'本轮处理已达到最大步骤限制（{self.max_iterations} 次模型决策），已停止。当前进度已记录，您可以在本会话中继续。',
            metadata=self.dst.reply_metadata('limit')))

    @property
    def checkpoint_failed(self):
        return self._checkpoint_failed

    async def checkpoint(self):
        """Commit this turn through its bound Store callback before publishing replies."""
        if self._checkpoint_failed:
            raise RuntimeError('A durable checkpoint failed; execution must stop')
        if self._checkpoint_callback:
            try:
                await self._checkpoint_callback(self.dst)
            except BaseException as error:
                self._checkpoint_failed = True
                self.checkpoint_cancelled = isinstance(error, asyncio.CancelledError)
                raise
        await self.publish_committed()

    async def publish_committed(self):
        """Notify the transport once, only after a successful checkpoint.

        Callback success means queued, not delivered. Failed notifications can be
        recovered from Store history and must never retry the model or its tools.
        """
        events = self.dst.events
        pending = events[self._publication_cursor:]
        self._publication_cursor = len(events)
        if self._channel_callback is None:
            return
        for event in pending:
            if event.type != 'bot_utter':
                continue
            committed = (await self._store.event_by_id(self.session_id, event.event_id)
                         if (self._group or self.group_trigger) and self._store else None)
            message = {'sender': 'bot', 'sender_id': 'default_bot', 'text': event.text,
                       'metadata': event.metadata, 'event_id': event.event_id,
                       **({'attachments': event.payload['attachments']} if event.payload.get('attachments') else {}),
                       'sequence': committed['sequence'] if committed else event.sequence, 'session_id': self.session_id}
            origin = event.payload.get('llm')
            if not origin and event.payload.get('llm_event_id'):
                owner = next((e for e in events if e.event_id == event.payload['llm_event_id']), None)
                origin = owner.payload.get('llm') if owner else None
            if origin:
                message['request_id'] = origin['request_id']
            try:
                await self._channel_callback(message)
            except Exception:
                logger.exception('Committed reply publication failed: %s', event.event_id)

    async def run(self):
        ownership = (self._execution_store.execution_guard(self.session_id)
                     if self._execution_store is not None else nullcontext(None))
        with ownership as guard, model_trace(self._trace, self.checkpoint):
            self._bridge.execution_fd = guard.fd if guard is not None else None
            try:
                return await self._run(executor=guard.identity if guard is not None else None)
            except PiModelError as error:
                raise ModelCallError(str(error), error_type=error.error_type or self._requests.models.last_error_type,
                                     code=error.code, phase=error.phase, request_id=error.request_id) from error

    async def _run(self, *, executor=None):
        previous = self.dst.execution
        current_run_id = None
        if previous.get('status') == 'running':
            raise RunInProgress('Previous run is still running. After confirming its executor has stopped, '
                                'record run_finished(status=interrupted) under exclusive session ownership.')
        initiating_id = self.group_trigger['input_event_id'] if self.group_trigger else self.input_event_id
        latest_id = initiating_id
        if not latest_id and (latest := self.dst.latest_user_event) is not None:
            latest_id = latest.event_id
        if previous and latest_id == previous.get('input_event_id'):
            return
        try:
            # Group cutoffs become authoritative only after run_started.
            messages = [] if self.group_trigger else self._context.working_messages()
            if not self.group_trigger and (not messages or messages[-1]['role'] not in ('user', 'toolResult')):
                return
            current_run_id, origin = self._delegation or (uuid4().hex, None)
            self.dst.append_event(Event(EventType.RUN_STARTED, {
                'input_event_id': latest_id, 'previous_run_id': previous.get('run_id'),
                'engine': 'pi', 'engine_version': '1.4.0',
                **({'executor': executor} if executor is not None else {}),
                **({'delegation': origin} if origin is not None else {}),
                **(self.group_trigger or {}),
            }, run_id=current_run_id))
            self._tools.bind_send(self.channel_lookup)
            if self.group_trigger:
                messages = self._context.working_messages()
            await self.checkpoint()
            self._tools.bind_input(initiating_id, self.group_trigger, run_id=current_run_id, group=self._group)
            self._context.bind_prompt(self.prompt, group=self._group, trigger=self.group_trigger)
            outcome = await self._bridge.run(self._worker_options(messages), self._requests.handle)
            await self._finish(outcome)
        except BaseException as error:
            await self._interrupt(current_run_id, error)
            raise

    def _worker_options(self, messages):
        from cota.llm.llm import LLM
        llm = self._context.model
        provider = llm.pi_provider() if isinstance(llm, LLM) else None
        identity = getattr(getattr(llm, 'client', None), 'model', None)
        if not isinstance(identity, str):
            identity = getattr(llm, 'name', None)
        capacity = getattr(llm, 'context_window', None)
        model = {'maxTokens': self.agent.dialogue.get('max_tokens', DEFAULT_DIALOGUE_MAX_TOKENS)}
        if isinstance(identity, str):
            model['id'] = identity
        if type(capacity) is int:
            model['contextWindow'] = capacity
        return {
            'messages': messages, 'imageResources': self._context.images.catalog(),
            'maxIterations': self.max_iterations,
            **({'provider': provider} if provider else {}),
            **self._tools.worker_options(),
            'model': model, 'compaction': self.agent.dialogue.get('compaction', {}),
            'cwd': self.agent.config_path or '.',
            'pythonExecutable': sys.executable,
            'uvExecutable': shutil.which('uv'),
            'skillPaths': self.agent.skill_paths,
        }

    async def _finish(self, outcome):
        if outcome.get('outputError') == 'invalid_model_output':
            self.dst.append_event(BotUtterEvent(
                '模型未能生成有效的回复，本轮已停止。已保存的工作会保留；这不代表任务已完成或附件已交付。',
                metadata=self.dst.reply_metadata('runtime')))
        elif outcome['status'] == 'limited' and not outcome.get('hasFinalReply'):
            self._finish_at_limit()
        status = outcome['status']
        error_type = 'ToolProtocolText' if outcome.get('outputError') else None
        if self._delegation and status == 'completed':
            final = self.dst.latest_bot_event
            if final is None or final.payload.get('llm', {}).get('stop_reason') != 'stop':
                status, error_type = 'failed', 'MissingReply'
        self._trace.record('run_finished', {
            'status': status, **({'error_type': error_type} if error_type else {}),
        })
        await self.checkpoint()

    async def _interrupt(self, run_id, error):
        await self._requests.interrupt(error)
        if not run_id or self.dst.execution.get('run_id') != run_id:
            return
        cancelled = isinstance(error, asyncio.CancelledError) or getattr(error, 'code', None) == 'cancelled'
        error_type = getattr(error, 'error_type', None)
        if not error_type and isinstance(error, PiModelError):
            error_type = self._requests.models.last_error_type
        failure = {
            'status': 'interrupted' if cancelled else 'failed',
            'error_type': error_type or type(error).__name__,
            'error': str(error),
        }
        if isinstance(error, PiExecutionError):
            for key in ('code', 'phase', 'request_id'):
                if (value := getattr(error, key, None)) is not None:
                    failure[key] = value
        # A failed final save still needs a correction in memory. Never retry
        # that save here or let a secondary failure mask the original error.
        self._trace.record('run_finished', failure)
        if not self.checkpoint_failed:
            try:
                await self.checkpoint()
            except Exception:
                pass
