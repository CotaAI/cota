"""Channel adapter registration, readiness and shutdown."""

import asyncio
import inspect
from typing import Any, Dict, Optional, List

from loguru import logger

from .base import BaseChannel
from .delivery import DeliveryDispatcher
from .outbound import OutboundRouter
from .queue import MessageBus
from .context import ChannelContext
from .registry import ChannelRegistry, validate_channels


class ChannelManager:
    """Own one set of adapters and their outbound workers per application."""

    def __init__(self, config: Dict[str, Any], bus: MessageBus, store=None, *,
                 registry=None, receive=None, dialogue_mode='direct'):
        self.config = config
        self.bus = bus
        self.store = store
        self.channels: Dict[str, BaseChannel] = {}
        self._dispatch_task: Optional[asyncio.Task] = None
        self._start_tasks = {}
        self.startup_failures = {}
        self.registry = registry if registry is not None else ChannelRegistry()
        self._receive = receive
        self.dialogue_mode = dialogue_mode
        self._http_mounted = False
        self._lifecycle = asyncio.Lock()
        self._shutdown: asyncio.Task | None = None
        limits = config.get("channel_limits", {})
        self._max_outbound = int(limits.get("max_outbound", 512))
        self._max_route_pending = int(limits.get("max_route_pending", 64))
        self._send_timeout = float(limits.get("send_timeout", 10.0))
        self._lifecycle_timeout = float(limits.get("lifecycle_timeout", 5.0))
        if min(self._max_outbound, self._max_route_pending, self._send_timeout, self._lifecycle_timeout) <= 0:
            raise ValueError("Channel limits must be positive")

        self._init_channels()
        self.delivery = None
        if store is not None:
            self.delivery = DeliveryDispatcher(store, self.channels,
                concurrency=limits.get('delivery_concurrency', 8),
                max_attempts=limits.get('delivery_max_attempts', 8),
                poll_interval=limits.get('delivery_poll_interval', .25),
                retry_delay=limits.get('delivery_retry_delay', 1),
                max_retry_delay=limits.get('delivery_max_retry_delay', 300),
                send_timeout=self._send_timeout,
                shutdown_timeout=limits.get('delivery_shutdown_timeout', self._lifecycle_timeout))

    def _init_channels(self) -> None:
        """根据配置初始化所有启用的 Channel"""
        for name, settings in validate_channels(self.config.get('channels', {})).items():
            if not settings.get('enabled', False):
                continue
            channel = self.registry.create(name, settings, self.bus)
            channel.bind(ChannelContext(name, self.dialogue_mode, self._receive))
            channel.validate()
            if channel.durable_delivery:
                scope = getattr(channel, 'delivery_scope', None)
                if not isinstance(scope, str) or not scope.strip() or len(scope) > 255:
                    raise ValueError(f'channels.{name}: durable delivery requires a stable nonempty scope (max 255)')
            self.channels[name] = channel
            logger.info('Channel {} enabled', name)

    def mount_http(self, app):
        """Register optional adapter routes before the HTTP listener starts."""
        from sanic import Blueprint
        if self._http_mounted:
            raise RuntimeError('Channel HTTP routes are already mounted')
        for name, channel in self.channels.items():
            blueprint = channel.http_blueprint()
            if inspect.isawaitable(blueprint):
                if inspect.iscoroutine(blueprint):
                    blueprint.close()
                raise ValueError(f'{name}.http_blueprint must be synchronous')
            if blueprint is not None:
                if not isinstance(blueprint, Blueprint):
                    raise ValueError(f'{name}.http_blueprint must return a Sanic Blueprint or None')
                app.blueprint(blueprint, url_prefix=f'/channels/{name}')
        self._http_mounted = True

    def _observe_start(self, name, task):
        if not task.cancelled():
            error = task.exception()
            if error is not None:
                self.startup_failures[name] = str(error)
                logger.error(f"Channel {name} failed: {error}")

    async def start_all(self) -> None:
        """Publish to adapters only after every start() has returned."""
        async with self._lifecycle:
            if self._shutdown is not None:
                await asyncio.shield(self._shutdown)
                self._shutdown = None
            if self._dispatch_task is not None:
                return
            self.startup_failures.clear()
            try:
                await self._start_adapters()
                router = OutboundRouter(self.bus, self.channels, self.store,
                    max_outbound=self._max_outbound, max_route_pending=self._max_route_pending,
                    send_timeout=self._send_timeout)
                self._dispatch_task = asyncio.create_task(router.run())
                if self.delivery:
                    self.delivery.channels = self.channels
                    await self.delivery.start()
            except BaseException:
                await self._ensure_shutdown()
                raise

    async def _start_adapters(self):
        for name, channel in self.channels.items():
            task = asyncio.create_task(channel.start())
            self._start_tasks[name] = task
            task.add_done_callback(lambda done, name=name: self._observe_start(name, done))
        if not self._start_tasks:
            return
        startup_timeout = max(getattr(channel, 'startup_timeout', 0) for channel in self.channels.values())
        timeout = max(self._lifecycle_timeout, startup_timeout)
        done, pending = await asyncio.wait(self._start_tasks.values(), timeout=timeout,
                                           return_when=asyncio.FIRST_EXCEPTION)
        for task in done:
            task.result()
        if pending:
            raise TimeoutError('Channel startup timed out')

    async def stop_all(self) -> None:
        async with self._lifecycle:
            await self._ensure_shutdown()

    async def _ensure_shutdown(self):
        # Rollback, Runner.stop and Application.close can all reach this path.
        # A cancelled caller must not cancel cleanup or run plugin.stop twice.
        if self._shutdown is None:
            self._shutdown = asyncio.create_task(self._stop_all())
        await asyncio.shield(self._shutdown)

    async def _stop_all(self):
        if self.delivery:
            # Execution has stopped producing replies; drain sends before
            # closing adapters. Unsent rows remain in Store for next startup.
            await self.delivery.stop()
        tasks = list(self._start_tasks.values())
        if self._dispatch_task:
            tasks.append(self._dispatch_task)
        for task in tasks:
            task.cancel()
        # Stop adapters concurrently so one unhealthy adapter cannot serialize shutdown.
        async def stop(channel):
            try:
                await channel.stop()
            finally:
                if isinstance(channel, BaseChannel):
                    await channel.cancel_tasks()
        stops = [asyncio.create_task(stop(channel)) for channel in self.channels.values()]
        all_tasks = tasks + stops
        if all_tasks:
            done, pending = await asyncio.wait(all_tasks, timeout=self._lifecycle_timeout)
            for task in done:
                if not task.cancelled():
                    error = task.exception()
                    if error is not None:
                        logger.error(f"Error stopping channel: {error}")
            for task in pending:
                task.cancel()
                task.add_done_callback(self._observe_shutdown)
            if pending:
                logger.error(f"{len(pending)} channel tasks exceeded shutdown timeout")
        self._start_tasks.clear()
        self._dispatch_task = None

    @staticmethod
    def _observe_shutdown(task):
        if not task.cancelled() and task.exception() is not None:
            logger.error(f"Channel shutdown task failed: {task.exception()}")

    def get_channel(self, name: str) -> Optional[BaseChannel]:
        """根据名称获取 Channel"""
        return self.channels.get(name)

    @property
    def enabled_channels(self) -> List[str]:
        """获取已启用的 Channel 列表"""
        return list(self.channels.keys())

    def get_status(self) -> Dict[str, Dict[str, Any]]:
        """获取所有 Channel 的状态"""
        return {
            name: {
                "enabled": True,
                "running": channel.is_running,
                "error": self.startup_failures.get(name) or getattr(channel, '_task_error', None)
            }
            for name, channel in self.channels.items()
        }
