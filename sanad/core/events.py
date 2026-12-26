"""Live events over PostgreSQL LISTEN/NOTIFY.

`publish` runs inside the caller's transaction, and PostgreSQL delivers a notification only when the
transaction commits: nobody hears about a message that was rolled back. Every instance keeps one
listening connection and passes events on to the browsers that are connected to it, so several
instances stay in step without a message broker.

Events carry names and ids, never texts: the browser fetches what it may see.
"""

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import datetime
from typing import Any
from uuid import UUID

import asyncpg
import structlog

from sanad.core.db import Conn

log = structlog.get_logger("events")

CHANNEL = "sanad_events"
QUEUE_SIZE = 200
KEEP_ALIVE_SECONDS = 15.0

Event = dict[str, Any]


def _plain(value: Any) -> str:
    return value.isoformat() if isinstance(value, datetime) else str(value)


async def publish(conn: Conn, topic: str | UUID, kind: str, **data: Any) -> None:
    """`topic` is the id of a workspace or of a conversation."""
    payload = json.dumps({"topic": str(topic), "event": {"type": kind, **data}}, default=_plain)
    await conn.execute("SELECT pg_notify($1, $2)", CHANNEL, payload)


class EventHub:
    def __init__(self, url: str) -> None:
        self.url = url
        self._topics: dict[str, set[asyncio.Queue[Event]]] = {}
        self._task: asyncio.Task[None] | None = None
        self._connected = asyncio.Event()
        self.closing = asyncio.Event()

    async def start(self) -> None:
        self.closing.clear()
        self._task = asyncio.create_task(self._listen(), name="events")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(self._connected.wait(), timeout=10)

    async def stop(self) -> None:
        self.closing.set()
        for queues in self._topics.values():
            for queue in queues:
                self._put(queue, {"type": "bye"})
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    @property
    def listening(self) -> bool:
        return self._connected.is_set()

    async def _listen(self) -> None:
        delay, first = 0.5, True
        while True:
            conn: Any = None
            try:
                conn = await asyncpg.connect(self.url)
                await conn.add_listener(CHANNEL, self._heard)
                self._connected.set()
                delay = 0.5
                if not first:  # something may have been missed: every browser loads again
                    for queues in self._topics.values():
                        for queue in queues:
                            self._put(queue, {"type": "resync"})
                first = False
                while True:
                    await asyncio.sleep(20)
                    await conn.fetchval("SELECT 1")
            except (OSError, asyncpg.PostgresError, asyncpg.InterfaceError, TimeoutError) as exc:
                self._connected.clear()
                log.warning("events_connection_lost", error=type(exc).__name__, retry_in=delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 15.0)
            finally:
                if conn is not None and not conn.is_closed():
                    with contextlib.suppress(Exception):
                        await conn.close(timeout=2)

    def _heard(self, _conn: object, _pid: int, _channel: str, payload: object) -> None:
        message = json.loads(str(payload))
        for queue in self._topics.get(message["topic"], ()):
            self._put(queue, message["event"])

    @staticmethod
    def _put(queue: asyncio.Queue[Event], event: Event) -> None:
        if queue.full():  # a browser that stopped reading: it loads everything when it wakes up
            while not queue.empty():
                queue.get_nowait()
            event = {"type": "resync"}
        queue.put_nowait(event)

    @contextlib.asynccontextmanager
    async def subscribe(self, topic: str | UUID) -> AsyncIterator[asyncio.Queue[Event]]:
        queue: asyncio.Queue[Event] = asyncio.Queue(QUEUE_SIZE)
        members = self._topics.setdefault(str(topic), set())
        members.add(queue)
        try:
            yield queue
        finally:
            members.discard(queue)
            if not members:
                self._topics.pop(str(topic), None)

    def watchers(self, topic: str | UUID) -> int:
        return len(self._topics.get(str(topic), ()))


def sse(event: str, data: Any) -> bytes:
    """One server-sent event."""
    body = json.dumps(data, ensure_ascii=False, separators=(",", ":"), default=_plain)
    return f"event: {event}\ndata: {body}\n\n".encode()


SSE_HEADERS = {
    # no-transform keeps proxies from compressing the stream, which would hold events back.
    "Cache-Control": "no-cache, no-transform",
    "X-Accel-Buffering": "no",
    "Connection": "keep-alive",
}
