"""Application tool registration, per-user execution views and process ownership."""
import asyncio
from copy import deepcopy
import logging
import re

from cota.executor.environment import NATIVE_TOOLS
from .base import Tool
from .extensions import PI_EXTENSION_TOOLS
from .policy import ToolPolicy, TOOL_GROUPS as TOOL_GROUPS, _expand_groups as _expand_groups

logger = logging.getLogger(__name__)

# send_files remains a reserved policy name for existing deployments.
RUNTIME_TOOLS = PI_EXTENSION_TOOLS | {'schedule', 'send_message', 'send_files', 'get_app_context'}


class ToolRegistry:
    """The Agent owns registrations. Each execution borrows a private tool view."""

    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self._policy = ToolPolicy()
        self._owner = None
        self._originals = {}
        self._process_tools = {}
        self._process_lock = asyncio.Lock()

    def register(self, tool: Tool) -> None:
        """Register an application tool without replacing any existing capability."""
        self._check_registration(tool.name, tool.parameters)
        self._tools[tool.name] = tool
        logger.debug(f"Registered tool: {tool.name}")

    def _check_registration(self, name, parameters):
        if not isinstance(name, str) or not re.fullmatch(r'[A-Za-z0-9_-]+', name):
            raise ValueError('Invalid tool name')
        if name in NATIVE_TOOLS | RUNTIME_TOOLS:
            raise ValueError(f'Tool name {name} is reserved for Pi tools')
        if name in self._tools:
            raise ValueError(f'Tool {name} is already registered')
        if not isinstance(parameters, dict):
            raise ValueError(f'Tool {name} must provide a parameter schema')

    def validate(self):
        """Check references after application setup, before starting a model run."""
        referenced = (self._policy.allow or set()) | self._policy.deny
        unknown = referenced - (self._tools.keys() | RUNTIME_TOOLS)
        if unknown:
            raise ValueError(f'Unknown configured tools: {", ".join(sorted(unknown))}')

    def for_execution(self, user_id: str | None) -> "ToolRegistry":
        """Bind tools and freeze the initial policy without taking ownership of clients."""
        self.validate()
        bound = ToolRegistry()
        bound._policy = deepcopy(self._policy)
        bound._owner = self
        bound._originals = self._tools.copy()
        bound._tools = {name: tool.for_execution(user_id) for name, tool in bound._originals.items()}
        return bound

    def get(self, name: str) -> Tool | None:
        """Get tool by name."""
        return self._tools.get(name)

    def list_tools(self) -> list[Tool]:
        """List all tools."""
        return list(self._tools.values())

    def list_tool_names(self) -> list[str]:
        """List all tool names."""
        return list(self._tools.keys())

    def set_policy(self, policy: ToolPolicy) -> None:
        """Set access policy."""
        self._policy = policy or ToolPolicy()

    def is_allowed(self, name: str) -> bool:
        """Apply the same policy to Pi tools supplied outside the Python registry."""
        return self._policy.is_allowed(name) and (self._owner is None or self._owner.is_allowed(name))

    def resolve(self, name: str) -> Tool | None:
        """Check policy and registration identity before exposing or calling a tool."""
        tool = self.get(name)
        if tool is None or not self._policy.is_allowed(tool) or not tool.enabled:
            return None
        if name in self._originals and self._owner.resolve(name) is not self._originals[name]:
            return None
        return tool

    def get_allowed_tools(self) -> list[Tool]:
        return [tool for name in self._tools if (tool := self.resolve(name)) is not None]

    def send_permissions(self) -> tuple[bool, bool]:
        full, files = self._policy.send_permissions()
        if self._owner is None:
            return full, files
        live_full, live_files = self._owner.send_permissions()
        return full and live_full, files and live_files

    async def connect_process(self, client) -> list[str]:
        """Register an explicit tool server during Bot setup and own its shutdown.

        Remote tools follow normal ToolPolicy and cannot replace existing tools.
        """
        async with self._process_lock:
            return await self._connect_process(client)

    async def _connect_process(self, client):
        from .proxy import ProxyTool
        if client._registry_owner is not None:
            raise ValueError('Tool process is already registered')
        # Claim before the first await, including across different registries.
        client._registry_owner = self
        try:
            schemas = await client.start()
            tools = {}
            for schema in schemas:
                name = schema.get('name') if isinstance(schema, dict) else None
                self._check_registration(name, schema.get('parameters') if isinstance(schema, dict) else None)
                if name in tools:
                    raise ValueError(f'Tool {name} is already registered')
                tools[name] = ProxyTool(schema, client)
            # Publish the validated batch atomically.
            self._tools.update(tools)
            self._process_tools[client] = tools
            return list(tools)
        except BaseException:
            try:
                await client.shutdown()
            finally:
                client._registry_owner = None
            raise

    async def disconnect_process(self, client) -> None:
        """Remove only this process's tools, allowing an explicit replacement."""
        async with self._process_lock:
            await self._disconnect_process(client)

    async def _disconnect_process(self, client):
        if client not in self._process_tools:
            return
        # Stop advertising every capability before waiting for in-flight RPCs to drain.
        for name, tool in self._process_tools.pop(client).items():
            if self._tools.get(name) is tool:
                self._tools.pop(name)
        try:
            await client.shutdown()
        finally:
            client._registry_owner = None

    async def cleanup(self) -> None:
        """Cleanup all tools."""
        for name, tool in list(self._tools.items()):
            if name in self._originals:
                continue
            try:
                await tool.cleanup()
            except Exception as e:
                logger.error(f"Error cleaning up tool {tool.name}: {e}")
        async with self._process_lock:
            for client in list(self._process_tools):
                try:
                    await self._disconnect_process(client)
                except Exception:
                    logger.exception('Error closing tool process')
