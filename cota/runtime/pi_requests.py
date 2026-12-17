"""Handle the Pi worker's acknowledged requests and ephemeral stream previews.

Pi owns the loop. Each handler returns only after the required Cota checkpoint.
"""
import asyncio
import json
import logging
from threading import Event as ThreadEvent

from cota.constant import DEFAULT_DIALOGUE_MAX_TOKENS
from cota.delegation import DelegatedBotTool
from cota.events.utils.tool import text_result
from cota.executor.tools.base import ToolWrapper
from cota.llm.observation import model_purpose, observe_model_call
from .pi_bridge import PiModelError
from .pi_models import PiModelObserver, public_message
from .pi_context import to_openai, tool_context_hint

logger = logging.getLogger(__name__)


class ModelCallError(PiModelError):
    """A provider request failed, distinct from a failed durable checkpoint."""


class PiRequests:
    """One worker connection with turn-local observations and tool bindings."""

    def __init__(self, context, trace, *, checkpoint, checkpoint_failed, delegation_store):
        self.context = context
        self.dst = context.dst
        self._tools = context.tools
        self._trace = trace
        self.models = PiModelObserver(trace, checkpoint)
        self.checkpoint = checkpoint
        self._checkpoint_failed = checkpoint_failed
        self._delegation_store = delegation_store
        self._subagent_steps = {}
        self.stream_callback = None
        self._stream_request_id = None

    async def handle(self, method, payload):
        if method == 'image_resource':
            try:
                return await asyncio.to_thread(self.context.images.load, payload['id'])
            except (OSError, ValueError):
                return {'error': 'Image resource unavailable; contents not reviewed'}
        if method == 'stream':
            await self._preview(payload)
            return {}
        if method == 'model_begin':
            if payload['purpose'] == 'subagent':
                parent_id = self._knowledge_call(payload['toolCallId'])
                payload = {**payload, 'parent_tool_event_id': parent_id}
            result = await self.models.begin(payload)
            if payload['purpose'] == 'dialogue':
                self._stream_request_id = result['request_id']
            return result
        if method == 'model_observation':
            return await self.models.observe(payload)
        if method == 'model_complete':
            return await self.models.complete(payload)
        if method == 'model_failed':
            return await self.models.fail(payload)
        if method == 'subagent_tool':
            return await self._knowledge_tool(payload)
        if method == 'subagent_model':
            return await self._knowledge_model(payload)
        if method == 'reject_output':
            if payload.get('error_type') != 'ToolProtocolText':
                raise ValueError('Unknown rejected output type')
            await self._trace.reject_output()
            return {}
        if method == 'skills_loaded':
            return await self._record_discovery(payload)
        if method == 'authorize_tool':
            self._trace.require_started(payload['toolCallId'], payload['name'], payload['args'])
            allowed = self._tools.authorize_pi(payload['name'])
            return {'allowed': allowed, 'reason': 'Tool permission or execution binding is unavailable or changed'}
        if method == 'tool_result':
            return await self._record_pi_result(payload)
        if method == 'prepare':
            return await self._prepare(payload)
        if method == 'summarize':
            # Pi supplies its own summary prompt/serialization. Cota supplies
            # the configured model transport and diagnostics, without tools.
            with model_purpose('compaction'):
                return await observe_model_call(self.context.model.generate_chat, {
                    'messages': to_openai(payload['messages'], payload['systemPrompt']),
                    'max_tokens': payload['maxTokens'],
                }, llm=self.context.llm)
        if method == 'compact':
            return await self._apply_compaction(payload)
        if method == 'model':
            return await self._adapter_model(payload)
        if method == 'tool':
            return await self._execute_tool(payload)
        if method == 'event':
            return await self._record_event(payload['event'])
        raise ValueError(f'Unknown Pi request: {method}')

    async def _preview(self, payload):
        if self.stream_callback is not None:
            try:
                await self.stream_callback({**payload, 'session_id': self._tools.session_id,
                                            'run_id': self.dst.execution.get('run_id')})
            except Exception:
                logger.warning('Live preview unavailable; committed delivery continues')

    async def interrupt(self, error):
        """Close previews even if a completed response failed to reach its checkpoint."""
        if self._stream_request_id and self.stream_callback is not None:
            try:
                async with asyncio.timeout(1):
                    await self._preview({'request_id': self._stream_request_id, 'phase': 'error'})
            except TimeoutError:
                pass
        try:
            await self.models.interrupt(error)
        except Exception:
            logger.warning('Could not finalize interrupted native model diagnostics')

    async def _prepare(self, payload):
        base, messages = self.context.request_messages(payload)
        tools = self._tools.schemas(payload.get('nativeTools', []), payload.get('extensionTools', []))
        if self._trace.debug_enabled and payload.get('executionBudget'):
            self._trace.preparation = {'execution_budget': payload['executionBudget']}
        await self.checkpoint()
        resources = self.context.images.catalog()
        return {**({'systemPrompt': base} if payload.get('native') is True else {}),
                'messages': self.context.working_messages(messages), 'runtimeContext': self.context.runtime_context,
                'tools': tools, 'imageResources': resources}

    async def _apply_compaction(self, payload):
        self._trace.record('context_compaction', self.context.compaction(payload))
        await self.checkpoint()
        return {'messages': self.context.working_messages(), 'imageResources': self.context.images.catalog()}

    async def _call_llm(self, messages, tools, *, tool_choice=None):
        return await observe_model_call(self.context.model.generate_chat, {
            'messages': messages,
            'max_tokens': self.context.agent.dialogue.get('max_tokens', DEFAULT_DIALOGUE_MAX_TOKENS),
            **({'tools': tools, 'tool_choice': 'auto'} if tools else {}),
            **({'tool_choice': tool_choice} if tool_choice is not None else {}),
        }, llm=self.context.llm)

    async def _adapter_model(self, payload):
        try:
            self._trace.image_projection = payload.get('contextBudget', {}).get('image_projection')
            if self._trace.debug_enabled:
                self._trace.preparation['context_budget'] = payload.get('contextBudget', {})
            response = await self._call_llm(to_openai(payload['messages'], payload['systemPrompt']), payload['tools'],
                                            tool_choice=payload.get('toolChoice'))
        except Exception as error:
            if self._checkpoint_failed():
                raise
            raise ModelCallError(str(error), error_type=type(error).__name__) from error
        return response

    def _knowledge_call(self, call_id):
        if not self._tools.extension_allowed('query_knowledge'):
            raise ValueError('Knowledge delegation is outside the authorized tool call')
        return self._trace.tool_source(call_id, 'query_knowledge')

    async def _knowledge_tool(self, payload):
        parent_id = self._knowledge_call(payload['toolCallId'])
        name, args = payload['name'], payload['args']
        cancelled = ThreadEvent()
        try:
            async with asyncio.timeout(payload['timeoutMs'] / 1000):
                result = await asyncio.to_thread(self._tools.knowledge.execute, name, args, cancelled=cancelled)
        except TimeoutError:
            result = {'content': [{'type': 'text', 'text': 'Knowledge file operation timed out.'}],
                      'details': {'status': 'timeout'}, 'isError': True}
        finally:
            cancelled.set()
        if self._trace.debug_enabled:
            self._subagent_steps.setdefault(parent_id, []).append({
                'tool': name, 'arguments': args, 'result': text_result(result['content']),
                'status': 'error' if result['isError'] else 'success',
            })
        return result

    async def _knowledge_model(self, payload):
        parent_id = self._knowledge_call(payload['toolCallId'])
        try:
            async with asyncio.timeout(payload['timeoutMs'] / 1000):
                with model_purpose('subagent', parent_tool_event_id=parent_id):
                    return await self._call_llm(to_openai(payload['messages'], payload['systemPrompt']),
                        payload['tools'], tool_choice='none' if payload['finalTurn'] else None)
        except Exception as error:
            if self._checkpoint_failed():
                raise
            return {'error_type': type(error).__name__}

    async def _record_discovery(self, payload):
        skills = [skill['name'] for skill in payload['skills']]
        inventory = payload.get('nativeTools')
        tools = self._tools.discover(inventory, has_resources=bool(skills or self.context.images.catalog()))
        logger.info('Run %s tools available: %s; unavailable: %s', self.dst.execution['run_id'],
                    ', '.join(t['name'] for t in tools if t['available']) or 'none',
                    '; '.join(f"{t['name']}: {t['reason']}" for t in tools if not t['available']) or 'none')
        self.dst.record_run_skills(self.dst.execution['run_id'], skills,
                                   discovery={**payload, 'tools': tools} if self._trace.debug_enabled else None,
                                   deploy=self._tools.deploy, environment=self._tools.environment.to_dict(),
                                   native_tools=inventory)
        await self.checkpoint()
        return {}

    async def _record_pi_result(self, payload):
        result = payload['result']
        model_result = {'content': result['content'], 'details': result.get('details') or {},
                        'isError': bool(result.get('isError'))}
        value = self._pi_tool_result_value(payload['name'], result)
        debug = None
        if payload['name'] == 'query_knowledge':
            start = self._trace.require_started(payload['toolCallId'], payload['name'], payload['args'])
            # A cancelled child can stop waiting before its model_begin
            # acknowledgment arrives. Retire it before the parent resumes.
            await self.models.interrupt(asyncio.CancelledError('Knowledge query ended'),
                                         parent_tool_event_id=start.event_id)
            if self._trace.debug_enabled:
                debug = {'subagent': {'parent_tool_event_id': start.event_id,
                    'status': model_result['details']['status'],
                    'tools': self._subagent_steps.pop(start.event_id, [])}}
        self._trace.result(payload['toolCallId'], payload['name'], payload['args'], value,
                           model_result, source='pi', resource=payload.get('resource'), debug=debug)
        await self.checkpoint()
        return {}

    async def _record_event(self, event):
        message = event.get('message', {})
        if message.get('role') == 'assistant':
            message = public_message(message)
        delegation = None
        if (event['type'] == 'tool_execution_start' and 'requestedArgs' in event
                and not event.get('executionBlocked')):
            tool = self._tools.resolve(event['toolName'])
            if isinstance(tool, DelegatedBotTool):
                delegation = tool.new_call()
        recorded = (self._trace.observe_assistant(message)
                    if event['type'] == 'message_end' and message.get('role') == 'assistant'
                    else self._trace.observe(event, delegation=delegation))
        acknowledgement = {}
        if recorded is not None and recorded.payload.get('llm'):
            acknowledgement['assistantMessage'] = next(
                m for m in reversed(self.dst.context_messages) if m['cotaEventId'] == recorded.event_id)
        if event['type'] == 'message_end' and message.get('role') == 'toolResult':
            result = next((e for e in reversed(self.dst.events)
                           if e.type == 'tool_result'
                           and e.run_id == self.dst.execution['run_id']
                           and e.payload['tool_call_id'] == message.get('toolCallId')
                           and e.tool == message.get('toolName')), None)
            if result:
                acknowledgement = {
                    'messageId': result.event_id, 'resultEventId': result.event_id,
                    'timestamp': int(result.timestamp * 1000), 'runId': result.run_id,
                }
        await self.checkpoint()
        await self._trace.link_model_debug(recorded)
        return acknowledgement

    @staticmethod
    def _pi_tool_result_value(name, result):
        """Keep useful execution facts; model output is already retained once."""
        if name in {'bash', 'powershell'} and isinstance(result.get('structuredContent'), dict):
            return {k: v for k, v in result['structuredContent'].items()
                    if k in {'exit_code', 'wall_time_seconds', 'truncated', 'full_output_path'}}
        if name == 'edit' and result.get('details', {}).get('diff'):
            details = result['details']
            return {'diff': details['diff'], 'first_changed_line': details.get('firstChangedLine')}
        if name in {'grep', 'find', 'ls', 'web_fetch', 'image_generate', 'image_understand'} and result.get('details'):
            return result['details']
        return text_result(result['content'])

    async def _execute_tool(self, payload):
        name, args, call_id = payload['name'], payload['args'], payload['toolCallId']
        start = self._trace.require_started(call_id, name, args)
        tool = self._tools.resolve(name)
        send_schema = self._tools.send_schema() if name == 'send_message' else None
        if tool is None and send_schema is None:
            reason = f'Tool not allowed: {name}'
            response = {'content': [{'type': 'text', 'text': reason}],
                        'details': {}, 'isError': True}
            self._trace.result(call_id, name, args, None, response, executed=False)
            await self.checkpoint()
            return response
        if send_schema is not None:
            raw_result = await self._tools.send_message(args, send_schema, start)
        elif isinstance(tool, DelegatedBotTool):
            if self._delegation_store is None or 'delegation' not in start.payload:
                raise ValueError('Bot delegation requires a committed tool start and a Store')
            raw_result = await tool.execute(task=args['task'], store=self._delegation_store, start=start,
                                            parent_session_id=self._tools.session_id)
        else:
            raw_result = await ToolWrapper(tool)(**args)
        if isinstance(raw_result, dict) and isinstance(raw_result.get('content'), list):
            model_result = {**raw_result, 'details': raw_result.get('details', {}),
                            'isError': bool(raw_result.get('isError'))}
        else:
            model_result = {'content': [{'type': 'text', 'text': json.dumps(raw_result, ensure_ascii=False)}],
                            'details': {}, 'isError': False}
        context = tool_context_hint(name, args, model_result)
        self._trace.result(call_id, name, args, raw_result, model_result, context=context)
        await self.checkpoint()
        return model_result
