"""Exams: questions with a known result, asked again whenever something changes.

A question passes when the bot answers and says what it must say, or when it admits that it does not
know. The second kind matters as much as the first: it catches a bot that starts to guess.
"""

import re
import time
from typing import Any
from uuid import UUID

from sanad import webhooks
from sanad.core.db import Conn, Row
from sanad.core.errors import Invalid
from sanad.core.events import publish
from sanad.core.jobs import Job, enqueue
from sanad.engine.answer import Answer, Asker, answer
from sanad.engine.text import plain_digits
from sanad.services import Services

MOST_QUESTIONS = 200


def grade(question: Any, done: Answer) -> tuple[bool, str]:
    """Passed or not, and why."""
    if question["expect"] == "unknown":
        if done.outcome == "unknown":
            return True, "Said that it does not know"
        return False, "Answered, although the sources do not say it"
    if done.outcome == "unknown":
        return False, "Said that it does not know"
    if done.outcome in ("chat", "handoff"):
        return False, "Took it for small talk"
    lost = [m for m in question["must_say"] if not says(done.text, m)]
    if lost:
        return False, f"Did not say: {', '.join(lost)}"
    if question["source_no"] and question["source_no"] not in {c["src"] for c in done.citations}:
        return False, "Used another source"
    return True, "Named both sides" if done.outcome == "disagree" else "Right"


def says(text: str, wanted: str) -> bool:
    """`500` is not in `1,500` and `5 days` not in `15 days`."""
    pattern = re.escape(plain_digits(wanted).casefold())
    return re.search(rf"(?<![\d,.]){pattern}(?!\d)", plain_digits(text).casefold()) is not None


async def start(conn: Conn, bot: Row, reason: str, account_id: UUID | None, writer: str) -> UUID:
    total = await conn.fetchval("SELECT count(*) FROM exam_question WHERE bot_id = $1", bot["id"])
    if not total:
        raise Invalid("Write at least one question first.", "NO_QUESTIONS")
    running = await conn.fetchval("SELECT id FROM exam_run WHERE bot_id = $1 AND status = 'running'", bot["id"])
    if running is not None:
        return UUID(str(running))
    run_id: UUID = await conn.fetchval(
        """INSERT INTO exam_run (workspace_id, bot_id, no, reason, strictness, writer, total, started_by)
           VALUES ($1, $2, (SELECT coalesce(max(no), 0) + 1 FROM exam_run WHERE bot_id = $2), $3, $4, $5, $6, $7) RETURNING id""",
        bot["workspace_id"], bot["id"], reason, bot["strictness"], writer, total, account_id,
    )  # fmt: skip
    await enqueue(conn, "exam", {"run": str(run_id)}, max_attempts=2)
    await publish(conn, bot["workspace_id"], "exam", id=run_id, bot=bot["id"])
    return run_id


async def after_change(conn: Conn, bot_id: UUID) -> None:
    """The knowledge changed. Wait a little: files often come in groups."""
    bot = await conn.fetchrow("SELECT * FROM bot WHERE id = $1 AND exam_auto", bot_id)
    if bot is not None and await conn.fetchval("SELECT count(*) FROM exam_question WHERE bot_id = $1", bot_id):
        await enqueue(conn, "exam_again", {"bot": str(bot_id)}, dedupe=f"exam_again:{bot_id}", delay_seconds=15)


async def again(app: Services, job: Job) -> None:
    bot = await app.db.fetchrow("SELECT * FROM bot WHERE id = $1", UUID(job.payload["bot"]))
    if bot is not None:
        async with app.db.transaction() as conn:
            await start(conn, bot, "The knowledge changed", None, "claude" if app.claude.on else "quote")
        app.jobs.wake()


async def run(app: Services, job: Job) -> None:
    run_id = UUID(job.payload["run"])
    row = await app.db.fetchrow("SELECT * FROM exam_run WHERE id = $1", run_id)
    if row is None or row["status"] != "running":
        return
    bot: Any = await app.db.fetchrow("SELECT * FROM bot WHERE id = $1", row["bot_id"])
    questions = await app.db.fetch(
        """SELECT * FROM exam_question q WHERE bot_id = $1
           AND NOT EXISTS (SELECT 1 FROM exam_result r WHERE r.run_id = $2 AND r.question_id = q.id) ORDER BY ord""",
        bot["id"], run_id,
    )  # fmt: skip
    asker = Asker(bot["id"], bot["name"], bot["strictness"], bot["instructions"], visitor=False)
    writer = app.claude if row["writer"] == "claude" else None
    for question in questions:
        clock = time.perf_counter()
        done = Answer("en")
        async for event in answer(
            app.db, app.models, writer, asker, question["question"], default_language=question["language"]
        ):
            if isinstance(event, Answer):
                done = event
        passed, why = grade(question, done)
        async with app.db.transaction() as conn:
            still = await conn.fetchval("SELECT id FROM exam_question WHERE id = $1 FOR SHARE", question["id"])
            if still is not None:
                await conn.execute(
                    """INSERT INTO exam_result (run_id, question_id, workspace_id, passed, outcome, why, text, sources, score, ms)
                       VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10) ON CONFLICT DO NOTHING""",
                    run_id, question["id"], bot["workspace_id"], passed, done.outcome, why, done.text,
                    sorted({c["src"] for c in done.citations}), done.trace.get("gate", {}).get("chance"),
                    round((time.perf_counter() - clock) * 1000),
                )  # fmt: skip
            await conn.execute(
                "UPDATE exam_run SET done = done + 1, passed = passed + $2 WHERE id = $1", run_id, int(passed)
            )
            await publish(conn, bot["workspace_id"], "exam", id=run_id, bot=bot["id"])
    async with app.db.transaction() as conn:
        final = await conn.fetchrow(
            "UPDATE exam_run SET status = 'done', finished_at = now() WHERE id = $1 RETURNING no, passed, total", run_id
        )
        before = await conn.fetchval(
            "SELECT passed FROM exam_run WHERE bot_id = $1 AND no < $2 AND status = 'done' ORDER BY no DESC LIMIT 1",
            bot["id"],
            final["no"],
        )
        await publish(conn, bot["workspace_id"], "exam", id=run_id, bot=bot["id"], status="done")
        await webhooks.emit(conn, bot["workspace_id"], "exam.finished", {
            "bot": bot["name"], "run": final["no"], "passed": final["passed"], "total": final["total"], "before": before,
        })  # fmt: skip
    app.jobs.wake()
