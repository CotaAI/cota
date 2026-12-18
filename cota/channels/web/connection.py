"""Private state for one WebSocket. Only the sender writes queued frames."""
import asyncio
from dataclasses import dataclass, field


@dataclass(eq=False)
class Connection:
    socket: object
    queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=128))
    sender: asyncio.Task | None = None
    user_id: str | None = None
    session_id: str | None = None
    token: str | None = field(default=None, repr=False)
    pending: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=128))
    replaying: bool = False
    handler: asyncio.Task | None = None
    sessions: set = field(default_factory=set)
    managed: bool = False
    cursors: dict = field(default_factory=dict)
    replay_session: str | None = None
    stream_queue: asyncio.Queue = field(default_factory=lambda: asyncio.Queue(maxsize=32))
    # One writer per connection. Unsubscribing invalidates even the frame
    # already dequeued by that writer while it waits for authorization.
    authorizing: str | None = None
    _available: asyncio.Event = field(default_factory=asyncio.Event)

    def enqueue(self, frame):
        self.queue.put_nowait(frame)
        self._available.set()

    async def enqueue_replay(self, frame):
        # Only this connection's replay may wait for space, never a broadcast.
        await asyncio.wait_for(self.queue.put(frame), 10)
        self._available.set()

    def preview(self, frame):
        if self.stream_queue.full():
            # Abandon incomplete previews. The committed message is independent.
            while not self.stream_queue.empty():
                self.stream_queue.get_nowait()
            frame = {**frame, 'phase': 'error', 'text': ''}
        self.stream_queue.put_nowait(frame)
        self._available.set()

    async def next_frame(self):
        # No await between checking both queues and arming the wakeup.
        while self.queue.empty() and self.stream_queue.empty():
            self._available.clear()
            await self._available.wait()
        return (self.stream_queue if self.queue.empty() else self.queue).get_nowait()

    def forget(self, session_id):
        self.sessions.discard(session_id)
        if self.authorizing == session_id:
            self.authorizing = None
        self.cursors.pop(session_id, None)
        for queue in (self.queue, self.stream_queue):
            for _ in range(queue.qsize()):
                frame = queue.get_nowait()
                if frame.get('session_id', self.session_id) != session_id:
                    queue.put_nowait(frame)
