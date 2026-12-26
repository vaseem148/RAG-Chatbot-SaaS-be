"""Tell other systems what happens here: signed, repeated when it fails, and written down.

The body is signed with HMAC-SHA256 over "<timestamp>.<body>". The address goes through the same guard as
the website reader, so a webhook cannot reach into our own network.
"""

import json
import time
from typing import Any
from uuid import UUID

from sanad.core.db import Conn
from sanad.core.errors import AppError
from sanad.core.jobs import Job, enqueue
from sanad.core.security import sign
from sanad.services import Services

EVENTS = ("conversation.waiting", "gap.opened", "source.failed", "exam.finished", "ping")


async def emit(conn: Conn, workspace_id: UUID, event: str, data: dict[str, Any]) -> None:
    """Inside the transaction of the change: no webhook speaks about something that did not happen."""
    for hook in await conn.fetch(
        "SELECT id FROM webhook WHERE workspace_id = $1 AND active AND ($2 = ANY (events) OR $2 = 'ping')",
        workspace_id,
        event,
    ):
        await send(conn, workspace_id, hook["id"], event, data)


async def send(conn: Conn, workspace_id: UUID, webhook_id: UUID, event: str, data: dict[str, Any]) -> UUID:
    delivery: UUID = await conn.fetchval(
        "INSERT INTO webhook_delivery (workspace_id, webhook_id, event, payload) VALUES ($1, $2, $3, $4) RETURNING id",
        workspace_id, webhook_id, event, data,
    )  # fmt: skip
    await enqueue(conn, "webhook", {"delivery": str(delivery)}, max_attempts=6)
    return delivery


async def deliver(app: Services, job: Job) -> None:
    row = await app.db.fetchrow(
        """SELECT d.*, w.url, w.secret, w.active FROM webhook_delivery d JOIN webhook w ON w.id = d.webhook_id WHERE d.id = $1""",
        UUID(job.payload["delivery"]),
    )
    if row is None or row["delivered_at"] is not None or not row["active"]:
        return
    body = json.dumps(
        {"id": str(row["id"]), "event": row["event"], "at": row["created_at"].isoformat(), "data": row["payload"]},
        ensure_ascii=False,
    ).encode()
    now = int(time.time())
    headers = {
        "Content-Type": "application/json", "X-Sanad-Event": row["event"], "X-Sanad-Delivery": str(row["id"]),
        "X-Sanad-Timestamp": str(now), "X-Sanad-Signature": f"sha256={sign(row['secret'], now, body)}",
    }  # fmt: skip
    clock = time.perf_counter()
    status, error = None, None
    try:
        answer = await app.fetcher.fetch(
            row["url"], method="POST", content=body, headers=headers, timeout=10, max_bytes=100_000
        )
        status = answer.status
        if not 200 <= status < 300:
            error = f"The other side answered with {status}."
    except AppError as exc:
        error = exc.message
    await app.db.execute(
        """UPDATE webhook_delivery SET attempts = attempts + 1, status = $2, error = $3, ms = $4,
                  delivered_at = CASE WHEN $3::text IS NULL THEN now() END WHERE id = $1""",
        row["id"], status, error, round((time.perf_counter() - clock) * 1000),
    )  # fmt: skip
    if error is not None:
        raise RuntimeError(error)
