"""Best-effort MessageBus routing. Store-backed retries live in delivery.py."""
import asyncio
from collections import deque

from loguru import logger

from .delivery import check_attachment_support


class OutboundRouter:
    """One FIFO worker per active destination, bounded across all destinations."""

    def __init__(self, bus, channels, store, *, max_outbound, max_route_pending, send_timeout):
        self.bus, self.channels, self.store = bus, channels, store
        self.max_outbound = max_outbound
        self.max_route_pending = max_route_pending
        self.send_timeout = send_timeout
        self._routes = {}
        self._pending = 0

    async def run(self):
        # Cancelling this consumer also cancels its workers. A later startup
        # creates a fresh router, with no tasks or capacity from this run.
        async with asyncio.TaskGroup() as workers:
            while (message := await self.bus.consume_outbound()) is not None:
                channel = self.channels.get(message.channel)
                if channel is None:
                    logger.warning('Unknown channel: {}', message.channel)
                    continue
                key = (message.channel, message.chat_id)
                queue = self._routes.get(key)
                if self._pending >= self.max_outbound or (queue is not None and len(queue) >= self.max_route_pending):
                    logger.error('Outbound queue full, delivery dropped for {}', key)
                    continue
                self._pending += 1
                if queue is None:
                    queue = self._routes[key] = deque([message])
                    workers.create_task(self._send_route(key, channel, queue))
                else:
                    queue.append(message)

    async def _send_route(self, key, channel, queue):
        try:
            while queue:
                message = queue.popleft()
                try:
                    await check_attachment_support(channel, self.store, message)
                    await asyncio.wait_for(channel.send(message), self.send_timeout)
                except Exception as error:
                    logger.error('Error sending to {}: {}', key, type(error).__name__)
                finally:
                    self._pending -= 1
        finally:
            self._pending -= len(queue)
            self._routes.pop(key, None)
