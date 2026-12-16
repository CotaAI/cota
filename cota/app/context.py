"""Application state is read lazily, under the identity of one committed input."""
import asyncio
from dataclasses import dataclass
from datetime import UTC, datetime
import inspect
import logging
import re
from typing import Any, Awaitable, Callable, Mapping, Literal

from cota.events.utils.immutable import freeze_json
from cota.executor.tools.base import FunctionTool
from cota.inputs import input_event_id, json_snapshot

READ_TIMEOUT = 5
MAX_RESULT_BYTES = 16384


@dataclass(frozen=True)
class ContextRequest:
    user_id: str
    session_id: str
    run_id: str
    channel: str
    input_context: Mapping[str, Any]
    scope: Literal['direct', 'group', 'scheduled'] = 'direct'


@dataclass(frozen=True)
class _Provider:
    description: str
    read: Callable[[ContextRequest], Awaitable[Any]]
    shared: bool


class ContextRegistry:
    """One registry per Application. Only the catalog is sent before a tool call."""

    def __init__(self):
        self._providers = {}
        self._frozen = False

    def register(self, name, provider, *, description, shared=False):
        if self._frozen:
            raise RuntimeError('Register context providers before Application startup completes')
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z][A-Za-z0-9_.-]{0,63}', name):
            raise ValueError('Invalid context provider name')
        if name in self._providers:
            raise ValueError(f'Duplicate context provider: {name}')
        if not isinstance(description, str) or not description.strip() or len(description) > 256:
            raise ValueError('Context description must contain 1 to 256 characters')
        if type(shared) is not bool:
            raise TypeError('shared must be boolean')
        if not inspect.iscoroutinefunction(provider):
            raise TypeError(f'{name} must be an async provider(ctx)')
        inspect.signature(provider).bind(None)
        self._providers[name] = _Provider(description.strip(), provider, shared)

    def freeze(self):
        self._frozen = True

    def close(self):
        self.freeze()
        self._providers.clear()

    def list(self, *, scope='direct'):
        return {name: item.description for name, item in self._providers.items()
                if scope == 'direct' or item.shared}

    async def read(self, name, ctx: ContextRequest):
        item = self._providers.get(name)
        if item is None or (ctx.scope != 'direct' and not item.shared):
            raise ValueError('Context unavailable for this request')
        try:
            async with asyncio.timeout(READ_TIMEOUT):
                result = await item.read(ctx)
            data = json_snapshot(result, MAX_RESULT_BYTES)
        except TimeoutError:
            raise ValueError('Context read timed out') from None
        except Exception as error:
            # ToolWrapper exposes exception text to the model. Keep business errors private.
            logging.getLogger(__name__).warning('Context %s failed (%s)', name, type(error).__name__)
            raise ValueError('Context read failed or returned invalid data') from None
        return {'observed_at': datetime.now(UTC).isoformat(), 'data': data}

    def bind(self, event, *, session_id, run_id, scope):
        catalog = self.list(scope=scope)
        if not catalog or event is None:
            return None
        meta = event.metadata
        owner, message_id, channel = (meta.get(key) for key in ('sender_id', 'message_id', 'channel'))
        if (meta.get('sender') != 'user' or not all(isinstance(v, str) and v.strip()
                                                     for v in (owner, message_id, channel))
                or event.event_id != input_event_id(message_id)):
            return None
        ctx = ContextRequest(owner, session_id, run_id, channel, freeze_json(event.payload.get('context', {})), scope)

        async def read(*, name):
            return await self.read(name, ctx)

        return FunctionTool('get_app_context', 'Read current application data on demand. Available sources:\n' +
                            '\n'.join(f'{key}: {desc}' for key, desc in catalog.items()),
                            {'type': 'object', 'additionalProperties': False, 'required': ['name'],
                             'properties': {'name': {'type': 'string', 'enum': list(catalog)}}}, read)
