"""Run a configured Bot as a tool with an independent, durable Pi turn."""
import asyncio
from dataclasses import dataclass
import json
import logging
from pathlib import Path
import re
from uuid import uuid4

import yaml

from cota.config import validate_bot_config
from cota.dst import DST
from cota.events import Event, UserUtterEvent
from cota.events.utils.delegation import SESSION_PREFIX
from cota.executor.tools.base import Tool, create_tool_schema

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DelegateSpec:
    name: str
    path: Path
    description: str
    version: str | None
    timeout: float
    reference: Path | None


def validate_delegation(delegate_of, delegates, dialogue, environment_type):
    if delegate_of is not None:
        if delegates or dialogue.get('mode', 'direct') != 'direct' or dialogue.get('use_proxy_user'):
            raise ValueError('A delegated Bot must use direct dialogue without proxying or further delegates')
        if delegate_of == 'service' and environment_type != 'none':
            raise ValueError('A service Bot cannot delegate to an unrestricted machine environment')


def validate_delegate_name(name):
    if not re.fullmatch(r'[A-Za-z][A-Za-z0-9_-]{0,63}', name):
        raise ValueError('tool names must start with a letter and contain up to 64 ASCII letters, digits, _ or -')


def discover_delegates(base):
    """Read tool metadata without opening the specialists' runtime resources."""
    base = Path(base).resolve()
    directory = base / 'bots'
    if not directory.exists():
        return []
    if not directory.is_dir():
        raise ValueError(f'{directory} must be a directory')
    specs = []
    for entry in sorted(directory.iterdir()):
        if entry.name.startswith('.'):
            continue
        if entry.is_dir():
            name, path, reference = entry.name, entry.resolve(), None
        elif entry.suffix.lower() in {'.yml', '.yaml'}:
            data = yaml.safe_load(entry.read_text(encoding='utf-8'))
            if (not isinstance(data, dict) or set(data) != {'path'}
                    or not isinstance(data['path'], str) or not data['path'].strip()):
                raise ValueError(f'{entry} must contain a nonempty path')
            name, path, reference = entry.stem, (entry.parent / data['path']).resolve(), entry
        else:
            continue
        try:
            validate_delegate_name(name)
        except ValueError as exc:
            raise ValueError(f'{entry}: {exc}') from exc
        if path == base:
            raise ValueError(f'{entry} cannot target its own Bot')
        manifest = path / 'agent.yml'
        if not manifest.is_file() or not (path / 'endpoints.yml').is_file():
            raise ValueError(f'{entry} must target a Bot directory with agent.yml and endpoints.yml')
        config = yaml.safe_load(manifest.read_text(encoding='utf-8'))
        try:
            validate_bot_config(config)
        except ValueError as error:
            raise ValueError(f'{manifest}: {error}') from error
        system = config.get('system', {})
        description = system.get('description', '').strip() or f'Delegate a task to {system.get("name") or name}.'
        version = system.get('version')
        timeout = config.get('dialogue', {}).get('run_timeout_seconds', 90)
        specs.append(DelegateSpec(name, path, description, version.strip() if version else None, timeout, reference))
    return specs


class DelegatedBotTool(Tool):
    def __init__(self, spec, parent_deploy):
        self.spec = spec
        self.parent_deploy = parent_deploy
        self._lock = asyncio.Lock()
        self._agent = None

    @property
    def name(self):
        return self.spec.name

    @property
    def description(self):
        return self.spec.description

    @property
    def parameters(self):
        return {**create_tool_schema({
            'task': {'type': 'string', 'description': 'A self-contained task with only the necessary facts.',
                     'minLength': 1, 'maxLength': 8000, 'pattern': r'\S'},
        }, ['task']), 'additionalProperties': False}

    def for_execution(self, user_id):
        # The definition and clients are shared. Invocation state lives on the stack.
        return self

    def new_call(self):
        return {'session_id': SESSION_PREFIX + uuid4().hex, 'run_id': uuid4().hex, 'bot': self.name,
                **({'version': self.spec.version} if self.spec.version else {})}

    async def _resources(self, store):
        async with self._lock:
            if self._agent is None:
                from cota.agent import Agent

                if (self.spec.path / 'app/main.py').is_file():
                    logger.warning('Delegated Bot %s skips app/main.py and its Context providers', self.name)
                agent = Agent.load_from_path(str(self.spec.path), store=store, delegate_of=self.parent_deploy)
                try:
                    await agent.async_setup()
                except BaseException:
                    await agent.cleanup()
                    raise
                self._agent = agent
            return self._agent

    async def cleanup(self):
        async with self._lock:
            agent, self._agent = self._agent, None
            if agent is not None:
                await agent.cleanup()

    async def execute(self, *, task, store, start, parent_session_id):
        ref = start.payload['delegation']
        parent = {'session_id': parent_session_id, 'run_id': start.run_id, 'tool_event_id': start.event_id}
        origin = {'bot': ref['bot'], 'parent': parent}
        if 'version' in ref:
            origin['version'] = ref['version']
        dst = DST(ref['session_id'], None)
        dst.append_event(UserUtterEvent(task, metadata={'source': 'delegation', 'delegated_from': parent}))
        try:
            return await self._run_child(store, dst, ref, origin)
        except asyncio.CancelledError:
            await self._reconcile_terminal(store, ref, origin, 'interrupted', 'CancelledError')
            raise

    async def _run_child(self, store, dst, ref, origin):
        from cota.runtime.pi_runtime import PiAgentRuntime

        await store.save(dst)
        deadline = asyncio.get_running_loop().time() + self.spec.timeout
        runtime = None
        try:
            async with asyncio.timeout_at(deadline):
                agent = await self._resources(store)
            dst.agent = agent
            dialogue = agent.dialogue
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                raise TimeoutError('Delegation setup used its time budget')
            runtime = PiAgentRuntime(agent, dst, dst.session_id, prompt=dialogue.get('prompt'),
                                     llm=dialogue.get('llm'), max_iterations=dialogue.get('max_iterations', 30),
                                     checkpoint=store.save, store=store, sanitize_errors=True,
                                     delegation=(ref['run_id'], origin), timeout=remaining)
            await runtime.run()
        except Exception as error:
            error_type = type(error).__name__
            timed_out = isinstance(error, TimeoutError)
            if runtime is not None and runtime.checkpoint_failed:
                if not (timed_out and runtime.checkpoint_cancelled):
                    raise  # Continuing the parent would acknowledge an uncommitted child run.
                await self._reconcile_terminal(store, ref, origin, 'failed', error_type)
            else:
                await self._record_setup_end(store, dst, ref, origin, 'failed', error_type)
            logger.warning('Delegated Bot %s/%s failed (%s)', self.name, ref['run_id'], error_type)
            return self._result('timeout' if timed_out else 'failed')
        status = dst.execution['status']
        final = dst.latest_bot_event
        reply = (final.text if status in {'completed', 'limited'} and final is not None
                 and final.payload.get('llm', {}).get('stop_reason') == 'stop' else '')
        return self._result(status, reply)

    async def _reconcile_terminal(self, store, ref, origin, status, error_type):
        # A cancelled save may have committed before returning to the runtime.
        saved = await store.load(ref['session_id'])
        if saved is None:
            return
        if saved.execution.get('status') == 'running':
            saved.append_event(Event('run_finished', {'status': status, 'error_type': error_type},
                                     run_id=ref['run_id']))
            await store.save(saved)
        else:
            await self._record_setup_end(store, saved, ref, origin, status, error_type)

    @staticmethod
    async def _record_setup_end(store, dst, ref, origin, status, error_type):
        if dst.execution:
            return  # PiAgentRuntime already owns these transitions.
        run_id = ref['run_id']
        dst.append_event(Event('run_started', {'input_event_id': dst.latest_user_event.event_id,
                                               'engine': 'pi', 'delegation': origin}, run_id=run_id))
        dst.append_event(Event('run_finished', {'status': status, 'error_type': error_type}, run_id=run_id))
        await store.save(dst)

    @staticmethod
    def _result(status, text=''):
        result = {'status': status}
        if text:
            result['reply'] = text[:8000]
            if len(text) > 8000:
                result['truncated'] = True
        return {'content': [{'type': 'text', 'text': json.dumps(result, ensure_ascii=False)}],
                'details': {}, 'isError': status != 'completed'}
