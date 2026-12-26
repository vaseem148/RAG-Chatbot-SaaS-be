"""What has to happen again and again. Every task may run on several instances at once."""

import functools

import structlog

from sanad import exams, gaps, knowledge, webhooks
from sanad.core.jobs import enqueue
from sanad.services import Services

log = structlog.get_logger("timetable")

MINUTE, HOUR = 60, 3600


def register(app: Services) -> None:
    for kind, handler in {
        "read_source": knowledge.read_source, "check_gap": gaps.check, "webhook": webhooks.deliver, "exam": exams.run, "exam_again": exams.again,
    }.items():  # fmt: skip
        app.jobs.on(kind, functools.partial(handler, app))
    for seconds, task in ((10 * MINUTE, expired), (HOUR, old), (HOUR, unused_files), (10 * MINUTE, websites)):
        app.jobs.every(seconds, task.__name__, functools.partial(task, app))


async def expired(app: Services) -> None:
    """Demo workspaces after a day, with the accounts that belonged only to them."""
    gone = await app.db.fetch("DELETE FROM workspace WHERE kind = 'demo' AND expires_at < now() RETURNING id")
    if gone:
        await app.db.execute(
            """DELETE FROM account a WHERE password_hash IS NULL AND email LIKE '%@kuruvi.example' AND email LIKE '%+%'
               AND NOT EXISTS (SELECT 1 FROM member m WHERE m.account_id = a.id)"""
        )
        log.info("demos_removed", count=len(gone))
    await app.db.execute("DELETE FROM session WHERE expires_at < now()")


async def old(app: Services) -> None:
    """Conversations past the date that the workspace has chosen, and our own records of work that is done."""
    await app.db.execute(
        """DELETE FROM conversation c USING workspace w WHERE w.id = c.workspace_id AND w.retention_days IS NOT NULL
           AND c.last_message_at < now() - make_interval(days => w.retention_days)"""
    )
    # The bot on the public demo website is shared by everybody: nothing stays there for long.
    await app.db.execute(
        """DELETE FROM conversation c USING workspace w WHERE w.id = c.workspace_id AND w.kind = 'demo' AND w.expires_at IS NULL
           AND c.last_message_at < now() - interval '1 day'"""
    )
    await app.db.execute("DELETE FROM job WHERE status IN ('done', 'dead') AND finished_at < now() - interval '7 days'")
    await app.db.execute("DELETE FROM webhook_delivery WHERE created_at < now() - interval '30 days'")


async def unused_files(app: Services) -> None:
    await app.db.execute(
        """DELETE FROM blob b WHERE created_at < now() - interval '1 hour'
           AND NOT EXISTS (SELECT 1 FROM source s WHERE s.file_sha = b.sha)
           AND NOT EXISTS (SELECT 1 FROM source_page p WHERE p.image_sha = b.sha)"""
    )


async def websites(app: Services) -> None:
    """Read websites again when their owners asked for it."""
    due = await app.db.fetch(
        """SELECT s.id FROM source s JOIN workspace w ON w.id = s.workspace_id
           WHERE s.refresh_days IS NOT NULL AND s.status IN ('ready', 'failed') AND w.kind = 'own'
             AND coalesce(s.read_at, s.created_at) < now() - make_interval(days => s.refresh_days) LIMIT 20"""
    )
    for row in due:
        async with app.db.transaction() as conn:
            await enqueue(
                conn, "read_source", {"source": str(row["id"])}, dedupe=f"refresh:{row['id']}", max_attempts=2
            )
