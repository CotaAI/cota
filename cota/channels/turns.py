"""Session ordering and priority for admitted turns. All operations are synchronous."""
import asyncio
from collections import deque
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .events import InboundMessage

Handler = Callable[[InboundMessage], Awaitable[Any]]


@dataclass(eq=False)
class Turn:
    inbound: InboundMessage
    handler: Handler | None
    result: asyncio.Future
    background: bool


class TurnQueue:
    """One active turn per session. Explicit input precedes queued optional work."""

    def __init__(self):
        self._waiting: dict[str, deque[Turn]] = {}
        self._ready = deque()
        self._active: dict[str, Turn] = {}

    def push(self, turn):
        key = turn.inbound.session_key
        if key not in self._waiting:
            self._waiting[key] = deque()
            self._ready.append(key)
        queue = self._waiting[key]
        if turn.background:
            queue.append(turn)
        else:
            index = next((i for i, item in enumerate(queue) if item.background), len(queue))
            queue.insert(index, turn)

    def take(self):
        if not self._ready:
            return None
        key = next((k for k in self._ready if not self._waiting[k][0].background), self._ready[0])
        self._ready.remove(key)
        turn = self._waiting[key].popleft()
        self._active[key] = turn
        return key, turn

    def finish(self, key):
        turn = self._active.pop(key)
        if self._waiting[key]:
            self._ready.append(key)
        else:
            del self._waiting[key]
        return turn

    def has_foreground(self, key):
        active = self._active.get(key)
        return bool((active and not active.background) or
                    any(not turn.background for turn in self._waiting.get(key, ())))

    def pop_background(self, result=None):
        """Remove one waiting turn, optionally by identity. Never evict active work."""
        for key, queue in self._waiting.items():
            for turn in reversed(queue):
                if not turn.background:
                    break
                if result is None or turn.result is result:
                    queue.remove(turn)
                    if not queue and key not in self._active:
                        del self._waiting[key]
                        self._ready.remove(key)
                    return turn
        return None

    def drain(self):
        """Stop dispatching queued turns. Active turns still finish normally."""
        queued = [turn for queue in self._waiting.values() for turn in queue]
        self._ready.clear()
        self._waiting = {key: deque() for key in self._active}
        return queued
