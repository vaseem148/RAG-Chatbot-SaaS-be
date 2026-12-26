"""A small job queue in PostgreSQL.

* `enqueue` inside a transaction: the job exists exactly when the change it belongs to does.
* A `dedupe` key makes a second equal job a no-op while the first one waits or runs.
* Workers claim with `FOR UPDATE SKIP LOCKED`, so they never take the same job or wait for each other.
* A failed job runs again with growing pauses; after `max_attempts` it is parked as `dead`.
* A worker keeps renewing the lease of its job. When a process dies, the lease runs out and another
  worker takes over.
"""

import asyncio
import contextlib
import random
import socket
import traceback
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog

from sanad.core.db import Conn, Database

log = structlog.get_logger("jobs")

LEASE_SECONDS = 60


@dataclass(frozen=True)
class Job:
    id: int
    kind: str
    payload: dict[str, Any]
    attempts: int
    max_attempts: int

    @property
    def last_attempt(self) -> bool:
        return self.attempts >= self.max_attempts


class Permanent(Exception):
    """Raised by a handler when trying again would not help."""


async def enqueue(
    conn: Conn,
    kind: str,
    payload: dict[str, Any] | None = None,
    *,
    dedupe: str | None = None,
    delay_seconds: float = 0,
    max_attempts: int = 4,
) -> None:
    await conn.execute(
        """INSERT INTO job (kind, payload, dedupe, run_at, max_attempts)
           VALUES ($1, $2, $3, now() + make_interval(secs => $4), $5)
           ON CONFLICT (dedupe) WHERE status IN ('queued', 'running') DO NOTHING""",
        kind, payload or {}, dedupe, float(delay_seconds), max_attempts,
    )  # fmt: skip


Handler = Callable[[Job], Awaitable[None]]
Periodic = Callable[[], Awaitable[None]]


class JobRunner:
    """Runs the workers and the timetable inside the API process."""

    def __init__(self, db: Database, *, workers: int = 2, poll_seconds: float = 1.0) -> None:
        self.db = db
        self.workers = workers
        self.poll_seconds = poll_seconds
        self.handlers: dict[str, Handler] = {}
        self._periodic: list[tuple[str, float, Periodic]] = []
        self._name = f"{socket.gethostname()}:{uuid.uuid4().hex[:6]}"
        self._wake = asyncio.Event()
        self._tasks: list[asyncio.Task[None]] = []

    def on(self, kind: str, handler: Handler) -> None:
        self.handlers[kind] = handler

    def every(self, seconds: float, name: str, run: Periodic) -> None:
        self._periodic.append((name, seconds, run))

    def wake(self) -> None:
        self._wake.set()

    async def start(self) -> None:
        self._tasks = [asyncio.create_task(self._work(f"{self._name}#{i}")) for i in range(self.workers)]
        self._tasks += [asyncio.create_task(self._repeat(*p)) for p in self._periodic]

    async def stop(self) -> None:
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        # What this process was working on can start again at once elsewhere.
        await self.db.execute(
            "UPDATE job SET status = 'queued', locked_by = NULL WHERE status = 'running' AND locked_by LIKE $1",
            f"{self._name}#%",
        )

    async def run_one(self, worker: str = "inline") -> bool:
        row = await self.db.fetchrow(
            """UPDATE job SET status = 'running', locked_by = $1, attempts = attempts + 1,
                      lease_until = now() + make_interval(secs => $2)
               WHERE id = (SELECT id FROM job
                           WHERE (status = 'queued' AND run_at <= now())
                              OR (status = 'running' AND lease_until < now())
                           ORDER BY run_at, id FOR UPDATE SKIP LOCKED LIMIT 1)
               RETURNING id, kind, payload, attempts, max_attempts""",
            worker, float(LEASE_SECONDS),
        )  # fmt: skip
        if row is None:
            return False
        job = Job(**dict(row))
        lease = asyncio.create_task(self._keep_lease(job.id))
        try:
            handler = self.handlers.get(job.kind)
            if handler is None:
                raise Permanent(f"No handler for {job.kind!r}")
            await handler(job)
        except Exception as exc:  # noqa: BLE001 - whatever it was, it goes into last_error
            dead = job.last_attempt or isinstance(exc, Permanent)
            pause = min(2.0**job.attempts, 300.0) * random.uniform(0.8, 1.2)  # noqa: S311
            await self.db.execute(
                """UPDATE job SET status = $2, last_error = $3, locked_by = NULL, lease_until = NULL,
                          run_at = now() + make_interval(secs => $4),
                          finished_at = CASE WHEN $2 = 'dead' THEN now() END
                   WHERE id = $1""",
                job.id, "dead" if dead else "queued", traceback.format_exc()[-4000:], pause,
            )  # fmt: skip
            log.warning("job_failed", kind=job.kind, id=job.id, dead=dead, error=f"{type(exc).__name__}: {exc}"[:200])
        else:
            await self.db.execute(
                "UPDATE job SET status = 'done', finished_at = now(), locked_by = NULL, lease_until = NULL WHERE id = $1",
                job.id,
            )
        finally:
            lease.cancel()
        return True

    async def drain(self, limit: int = 200) -> int:
        """Run everything that is due (tests and the preparation of the demo)."""
        count = 0
        while count < limit and await self.run_one():
            count += 1
        return count

    async def _keep_lease(self, job_id: int) -> None:
        while True:
            await asyncio.sleep(LEASE_SECONDS / 3)
            with contextlib.suppress(Exception):
                await self.db.execute(
                    "UPDATE job SET lease_until = now() + make_interval(secs => $2) WHERE id = $1 AND status = 'running'",
                    job_id, float(LEASE_SECONDS),
                )  # fmt: skip

    async def _work(self, worker: str) -> None:
        while True:
            try:
                if await self.run_one(worker):
                    continue
            except Exception:
                log.exception("worker_error")
            self._wake.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._wake.wait(), timeout=self.poll_seconds)

    async def _repeat(self, name: str, seconds: float, run: Periodic) -> None:
        while True:
            try:
                await run()
            except Exception:
                log.exception("periodic_failed", task=name)
            await asyncio.sleep(seconds)
