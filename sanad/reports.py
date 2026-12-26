"""The numbers of the home page and of the reports. Days follow the clock of the workspace."""

from datetime import UTC, date, datetime, timedelta
from typing import Any
from uuid import UUID

from sanad.core.db import Database


async def report(db: Database, workspace_id: UUID, bot_id: UUID, days: int) -> dict[str, Any]:
    offset = await db.fetchval("SELECT utc_offset_min FROM workspace WHERE id = $1", workspace_id)
    today = (datetime.now(UTC) + timedelta(minutes=offset)).date()
    first = today - timedelta(days=days - 1)
    args = (workspace_id, bot_id, offset, first, today)
    real = """FROM message m JOIN conversation c ON c.id = m.conversation_id
              WHERE m.workspace_id = $1 AND m.bot_id = $2 AND m.role = 'bot' AND c.channel <> 'playground'
                AND (m.created_at + make_interval(mins => $3))::date BETWEEN $4 AND $5"""
    daily = await db.fetch(
        f"""SELECT (m.created_at + make_interval(mins => $3))::date AS day, m.outcome, count(*) AS n {real}
            AND m.outcome IN ('answered', 'partly', 'disagree', 'unknown') GROUP BY 1, 2""",
        *args,
    )
    now = await _totals(db, real, args)
    before = await _totals(
        db, real, (workspace_id, bot_id, offset, first - timedelta(days=days), first - timedelta(days=1))
    )
    by_day: dict[date, dict[str, int]] = {first + timedelta(days=i): {} for i in range(days)}
    for row in daily:
        by_day[row["day"]][row["outcome"]] = row["n"]
    hours = await db.fetch(
        f"""SELECT extract(isodow FROM m.created_at + make_interval(mins => $3))::int AS weekday,
                   extract(hour FROM m.created_at + make_interval(mins => $3))::int AS hour, count(*) AS n {real}
            AND m.outcome IN ('answered', 'partly', 'disagree', 'unknown') GROUP BY 1, 2""",
        *args,
    )
    languages = await db.fetch(
        f"SELECT m.language, count(*) AS n {real} AND m.outcome IN ('answered', 'partly', 'disagree', 'unknown') GROUP BY 1 ORDER BY 2 DESC",
        *args,
    )
    sources = await db.fetch(
        f"""SELECT (x ->> 'src')::int AS src, count(DISTINCT m.id) AS n, count(DISTINCT m.id) FILTER (WHERE m.rating = 1) AS good,
                   count(DISTINCT m.id) FILTER (WHERE m.rating = -1) AS bad
            {real.replace("WHERE", "CROSS JOIN LATERAL jsonb_array_elements(m.citations) x WHERE", 1)}
            AND m.outcome <> 'unknown' GROUP BY 1 ORDER BY 2 DESC LIMIT 12""",
        *args,
    )
    names = {r["no"]: r for r in await db.fetch("SELECT no, title, kind FROM source WHERE bot_id = $1", bot_id)}
    unused = await db.fetch(
        """SELECT no, title, kind FROM source s WHERE bot_id = $1 AND status = 'ready' AND NOT EXISTS (
             SELECT 1 FROM message m CROSS JOIN LATERAL jsonb_array_elements(m.citations) x
             WHERE m.workspace_id = $2 AND m.bot_id = $1 AND m.role = 'bot' AND m.outcome <> 'unknown' AND (x ->> 'src')::int = s.no
               AND m.created_at > now() - make_interval(days => $3)) ORDER BY no""",
        bot_id, workspace_id, days,
    )  # fmt: skip
    return {
        "from": first, "to": today, "now": now, "before": before,
        "days": [{"day": day, **{k: found.get(k, 0) for k in ("answered", "partly", "disagree", "unknown")}} for day, found in by_day.items()],
        "hours": [[r["weekday"], r["hour"], r["n"]] for r in hours],
        "languages": [{"language": r["language"], "n": r["n"]} for r in languages],
        "sources": [
            {"no": r["src"], "title": names[r["src"]]["title"], "kind": names[r["src"]]["kind"], "n": r["n"], "good": r["good"], "bad": r["bad"]}
            for r in sources if r["src"] in names
        ],
        "unused": [dict(r) for r in unused],
    }  # fmt: skip


async def _totals(db: Database, real: str, args: tuple[Any, ...]) -> dict[str, Any]:
    row = await db.fetchrow(
        f"""SELECT count(*) FILTER (WHERE m.outcome IN ('answered', 'partly', 'disagree', 'unknown')) AS questions,
                   count(*) FILTER (WHERE m.outcome IN ('answered', 'partly', 'disagree')) AS answered,
                   count(*) FILTER (WHERE m.outcome = 'unknown') AS unknown,
                   count(DISTINCT c.id) AS conversations,
                   count(DISTINCT c.id) FILTER (WHERE m.outcome = 'handoff') AS handoffs,
                   count(*) FILTER (WHERE m.rating = 1) AS good, count(*) FILTER (WHERE m.rating = -1) AS bad,
                   (percentile_cont(0.5) WITHIN GROUP (ORDER BY m.ms) FILTER (WHERE m.outcome <> 'chat'))::int AS median_ms,
                   coalesce(sum(m.cost_usd), 0)::float8 AS cost {real}""",
        *args,
    )
    assert row is not None
    return dict(row)


async def home(db: Database, workspace_id: UUID, bot_id: UUID) -> dict[str, Any]:
    """What needs somebody today."""
    row = await db.fetchrow(
        """SELECT
             (SELECT count(*) FROM conversation WHERE bot_id = $1 AND status = 'waiting') AS waiting,
             (SELECT min(waiting_since) FROM conversation WHERE bot_id = $1 AND status = 'waiting') AS waiting_since,
             (SELECT count(*) FROM gap WHERE bot_id = $1 AND status = 'open') AS gaps,
             (SELECT coalesce(sum(times), 0) FROM gap WHERE bot_id = $1 AND status = 'open') AS gap_times,
             (SELECT count(*) FROM conflict WHERE bot_id = $1 AND status = 'open') AS conflicts,
             (SELECT count(*) FROM source WHERE bot_id = $1 AND status = 'failed') AS failed,
             (SELECT count(*) FROM source WHERE bot_id = $1 AND version > 0) AS sources,
             (SELECT count(*) FROM bot_site WHERE bot_id = $1 AND allowed) AS sites""",
        bot_id,
    )
    assert row is not None
    top = await db.fetch(
        "SELECT no, question, language, times, last_asked_at FROM gap WHERE bot_id = $1 AND status = 'open' ORDER BY times DESC, last_asked_at DESC LIMIT 5",
        bot_id,
    )
    exam = await db.fetchrow(
        "SELECT no, passed, total, finished_at FROM exam_run WHERE bot_id = $1 AND status = 'done' ORDER BY no DESC LIMIT 1",
        bot_id,
    )
    talks = await db.fetch(
        """SELECT id, no, subject, status, language, unknowns, questions, rating, last_message_at FROM conversation
           WHERE workspace_id = $1 AND bot_id = $2 AND channel <> 'playground' ORDER BY last_message_at DESC LIMIT 6""",
        workspace_id, bot_id,
    )  # fmt: skip
    return {
        "todo": dict(row),
        "gaps": [{"no": g["no"], "question": g["question"], "language": g["language"], "times": g["times"], "at": g["last_asked_at"]} for g in top],
        "exam": dict(exam) if exam else None,
        "conversations": [
            {"id": t["id"], "no": t["no"], "subject": t["subject"], "status": t["status"], "language": t["language"],
             "unknowns": t["unknowns"], "questions": t["questions"], "rating": t["rating"], "at": t["last_message_at"]} for t in talks
        ],
    }  # fmt: skip
