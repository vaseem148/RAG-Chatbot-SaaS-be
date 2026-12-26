"""Making a bot better: questions without an answer, sources that disagree, and exams."""

from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter
from pydantic import Field

from sanad import exams, gaps
from sanad.core.db import Row
from sanad.core.errors import Invalid, NotFound
from sanad.core.events import publish
from sanad.engine import lang
from sanad.routes.deps import AgentDesk, App, Body, Desk, ViewDesk, audit
from sanad.routes.sources import mute

router = APIRouter(prefix="/ws/{wid}/bots/{bid}", tags=["review"])


# --- Gaps ----------------------------------------------------------------------------------------


def gap_view(g: Row) -> dict[str, Any]:
    return {
        "no": g["no"], "question": g["question"], "language": g["language"], "times": g["times"], "status": g["status"], "closest": g["closest"],
        "firstAt": g["first_asked_at"], "lastAt": g["last_asked_at"], "settledAt": g["settled_at"],
    }  # fmt: skip


@router.get("/gaps")
async def all_gaps(app: App, desk: ViewDesk, status: Literal["open", "answered", "ignored"] = "open") -> dict[str, Any]:
    wanted = ["open", "checking"] if status == "open" else [status]
    rows = await app.db.fetch(
        """SELECT g.*, array(SELECT DISTINCT q.language FROM gap_question q WHERE q.gap_id = g.id) AS languages
           FROM gap g WHERE bot_id = $1 AND status = ANY ($2)
           ORDER BY CASE WHEN $3 THEN times ELSE 0 END DESC, coalesce(settled_at, last_asked_at) DESC LIMIT 200""",
        desk.bot["id"], wanted, status == "open",
    )  # fmt: skip
    counts = {
        r["status"]: r["n"]
        for r in await app.db.fetch(
            "SELECT status, count(*) AS n FROM gap WHERE bot_id = $1 GROUP BY 1", desk.bot["id"]
        )
    }
    return {
        "items": [gap_view(r) | {"languages": r["languages"]} for r in rows],
        "counts": {
            "open": counts.get("open", 0) + counts.get("checking", 0),
            "answered": counts.get("answered", 0),
            "ignored": counts.get("ignored", 0),
        },
    }


async def _gap(conn: Any, desk: Desk, no: int) -> Row:
    row: Row | None = await conn.fetchrow("SELECT * FROM gap WHERE bot_id = $1 AND no = $2", desk.bot["id"], no)
    if row is None:
        raise NotFound("This question")
    return row


@router.get("/gaps/{no}")
async def one_gap(no: int, app: App, desk: ViewDesk) -> dict[str, Any]:
    row = await _gap(app.db, desk, no)
    asked = await app.db.fetch(
        """SELECT q.*, c.no AS talk FROM gap_question q LEFT JOIN conversation c ON c.id = q.conversation_id
           WHERE q.gap_id = $1 ORDER BY q.created_at DESC LIMIT 60""",
        row["id"],
    )
    written = await app.db.fetchrow("SELECT id, question, answer FROM qa WHERE id = $1", row["qa_id"])
    who = await app.db.fetchval("SELECT name FROM account WHERE id = $1", row["settled_by"])
    return gap_view(row) | {
        "settledBy": who, "answer": dict(written) if written else None,
        "asked": [
            {"question": a["question"], "language": a["language"], "at": a["created_at"], "works": a["now_answered"],
             "conversation": a["conversation_id"], "no": a["talk"]} for a in asked
        ],
    }  # fmt: skip


class GapAnswer(Body):
    question: str = Field(min_length=3, max_length=500)
    answer: str = Field(min_length=1, max_length=4000)


@router.post("/gaps/{no}/answer")
async def answer_gap(no: int, body: GapAnswer, app: App, desk: AgentDesk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        row = await _gap(conn, desk, no)
        if row["qa_id"] is not None:  # it was answered before, and the answer did not help
            await conn.execute("DELETE FROM qa WHERE id = $1", row["qa_id"])
        await gaps.write_answer(conn, desk.bot, row, body.question, body.answer, desk.me.id)
        await audit(conn, desk, "Answered a question from visitors", body.question)
    app.jobs.wake()
    return {"ok": True}


class GapStatus(Body):
    status: Literal["open", "ignored"]


@router.post("/gaps/{no}/status")
async def move_gap(no: int, body: GapStatus, app: App, desk: AgentDesk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        row = await _gap(conn, desk, no)
        await conn.execute(
            "UPDATE gap SET status = $2, settled_by = $3, settled_at = CASE WHEN $2 = 'open' THEN NULL ELSE now() END WHERE id = $1",
            row["id"], body.status, desk.me.id if body.status == "ignored" else None,
        )  # fmt: skip
        await publish(conn, desk.id, "gap", id=row["id"], status=body.status)
    return {"ok": True}


# --- Conflicts -----------------------------------------------------------------------------------


@router.get("/conflicts")
async def all_conflicts(
    app: App, desk: ViewDesk, status: Literal["open", "settled", "ignored"] = "open"
) -> dict[str, Any]:
    rows = await app.db.fetch(
        """SELECT c.*, a.title AS a_title, a.kind AS a_kind, a.read_at AS a_read, b.title AS b_title, b.kind AS b_kind, b.read_at AS b_read,
                  pa.title AS a_page_title, pb.title AS b_page_title, pa.url AS a_url, pb.url AS b_url, w.name AS who
           FROM conflict c JOIN source a ON a.bot_id = c.bot_id AND a.no = c.a_source JOIN source b ON b.bot_id = c.bot_id AND b.no = c.b_source
             LEFT JOIN source_page pa ON pa.source_id = a.id AND pa.no = c.a_page
             LEFT JOIN source_page pb ON pb.source_id = b.id AND pb.no = c.b_page
             LEFT JOIN account w ON w.id = c.settled_by
           WHERE c.bot_id = $1 AND c.status = $2 ORDER BY coalesce(c.settled_at, c.created_at) DESC""",
        desk.bot["id"], status,
    )  # fmt: skip
    counts = {
        r["status"]: r["n"]
        for r in await app.db.fetch(
            "SELECT status, count(*) AS n FROM conflict WHERE bot_id = $1 GROUP BY 1", desk.bot["id"]
        )
    }

    def side(r: Row, s: str) -> dict[str, Any]:
        return {
            "src": r[f"{s}_source"], "title": (r[f"{s}_page_title"] if r[f"{s}_kind"] == "site" else None) or r[f"{s}_title"], "kind": r[f"{s}_kind"],
            "page": r[f"{s}_page"], "sentence": r[f"{s}_sentence"], "quote": r[f"{s}_quote"], "value": r[f"{s}_value"], "readAt": r[f"{s}_read"],
            "url": r[f"{s}_url"],
        }  # fmt: skip

    return {
        "items": [{"id": r["id"], "status": r["status"], "outdated": r["outdated"], "foundAt": r["created_at"], "settledAt": r["settled_at"],
                   "settledBy": r["who"], "a": side(r, "a"), "b": side(r, "b")} for r in rows],
        "counts": {k: counts.get(k, 0) for k in ("open", "settled", "ignored")},
    }  # fmt: skip


class Decision(Body):
    status: Literal["settled", "ignored", "open"]
    outdated: Literal["a", "b"] | None = None


@router.post("/conflicts/{cid}")
async def decide(cid: UUID, body: Decision, app: App, desk: AgentDesk) -> dict[str, Any]:
    """The outdated sentence is not used any more. The file itself is not changed."""
    if (body.status == "settled") != (body.outdated is not None):
        raise Invalid("Say which of the two is outdated.")
    async with app.db.transaction() as conn:
        row = await conn.fetchrow(
            "SELECT * FROM conflict WHERE id = $1 AND bot_id = $2 FOR UPDATE", cid, desk.bot["id"]
        )
        if row is None:
            raise NotFound("This pair")
        for side in ("a", "b"):
            source = await conn.fetchval(
                "SELECT id FROM source WHERE bot_id = $1 AND no = $2", desk.bot["id"], row[f"{side}_source"]
            )
            if side == body.outdated or side == row["outdated"]:
                await mute(conn, source, row[f"{side}_sentence"], side == body.outdated)
        await conn.execute(
            """UPDATE conflict SET status = $2, outdated = $3, settled_by = CASE WHEN $2 = 'open' THEN NULL ELSE $4::uuid END,
                      settled_at = CASE WHEN $2 = 'open' THEN NULL ELSE now() END WHERE id = $1""",
            cid, body.status, body.outdated, desk.me.id,
        )  # fmt: skip
        if body.outdated:
            kept = "b" if body.outdated == "a" else "a"
            await audit(
                conn,
                desk,
                "Settled a conflict",
                f"{row[f'{kept}_value']} is right, {row[f'{body.outdated}_value']} is outdated",
            )
        await publish(conn, desk.id, "conflicts", bot=desk.bot["id"])
        await exams.after_change(conn, desk.bot["id"])
    return {"ok": True}


# --- Exams ---------------------------------------------------------------------------------------


def _question_view(q: Row) -> dict[str, Any]:
    return {
        "id": q["id"],
        "question": q["question"],
        "language": q["language"],
        "expect": q["expect"],
        "mustSay": q["must_say"],
        "source": q["source_no"],
    }


def _run_view(r: Row) -> dict[str, Any]:
    return {
        "no": r["no"], "status": r["status"], "reason": r["reason"], "strictness": r["strictness"], "writer": r["writer"], "total": r["total"],
        "done": r["done"], "passed": r["passed"], "startedAt": r["started_at"], "finishedAt": r["finished_at"],
    }  # fmt: skip


@router.get("/exam")
async def exam(app: App, desk: ViewDesk) -> dict[str, Any]:
    questions = await app.db.fetch("SELECT * FROM exam_question WHERE bot_id = $1 ORDER BY ord, id", desk.bot["id"])
    runs = await app.db.fetch("SELECT * FROM exam_run WHERE bot_id = $1 ORDER BY no DESC LIMIT 30", desk.bot["id"])
    return {
        "questions": [_question_view(q) for q in questions],
        "runs": [_run_view(r) for r in runs],
        "auto": desk.bot["exam_auto"],
    }


@router.get("/exam/runs/{no}")
async def exam_run(no: int, app: App, desk: ViewDesk) -> dict[str, Any]:
    run = await app.db.fetchrow("SELECT * FROM exam_run WHERE bot_id = $1 AND no = $2", desk.bot["id"], no)
    if run is None:
        raise NotFound("This exam")
    rows = await app.db.fetch(
        """SELECT r.*, b.passed AS before FROM exam_result r
             LEFT JOIN exam_result b ON b.question_id = r.question_id AND b.run_id = (
               SELECT id FROM exam_run WHERE bot_id = $2 AND no < $3 AND status = 'done' ORDER BY no DESC LIMIT 1)
           WHERE r.run_id = $1""",
        run["id"], desk.bot["id"], no,
    )  # fmt: skip
    return _run_view(run) | {
        "results": [
            {"question": r["question_id"], "passed": r["passed"], "before": r["before"], "outcome": r["outcome"], "why": r["why"], "text": r["text"],
             "sources": r["sources"], "score": r["score"], "ms": r["ms"]} for r in rows
        ]
    }  # fmt: skip


@router.post("/exam/run", status_code=201)
async def run_exam(app: App, desk: AgentDesk) -> dict[str, Any]:
    app.limiter.hit(f"exam:{desk.id}", capacity=6, per_seconds=60)
    async with app.db.transaction() as conn:
        run_id = await exams.start(
            conn, desk.bot, f"Started by {desk.me.name}", desk.me.id, "claude" if app.claude.on else "quote"
        )
        no = await conn.fetchval("SELECT no FROM exam_run WHERE id = $1", run_id)
    app.jobs.wake()
    return {"no": no}


class ExamQuestion(Body):
    question: str = Field(min_length=3, max_length=500)
    expect: Literal["answer", "unknown"] = "answer"
    must_say: list[str] = Field(default_factory=list, max_length=6)
    source: int | None = None


async def _tidy(app: App, desk: Desk, body: ExamQuestion) -> tuple[list[str], str]:
    if body.source is not None and not await app.db.fetchval(
        "SELECT 1 FROM source WHERE bot_id = $1 AND no = $2", desk.bot["id"], body.source
    ):
        raise NotFound("This source")
    say = [m.strip()[:100] for m in body.must_say if m.strip()] if body.expect == "answer" else []
    return say, lang.detect(body.question)


@router.post("/exam/questions", status_code=201)
async def add_question(body: ExamQuestion, app: App, desk: AgentDesk) -> dict[str, Any]:
    say, language = await _tidy(app, desk, body)
    async with app.db.transaction() as conn:
        count = await conn.fetchval("SELECT count(*) FROM exam_question WHERE bot_id = $1", desk.bot["id"])
        if count >= exams.MOST_QUESTIONS:
            raise Invalid(f"An exam can have up to {exams.MOST_QUESTIONS} questions.")
        row = await conn.fetchrow(
            """INSERT INTO exam_question (workspace_id, bot_id, ord, question, language, expect, must_say, source_no)
               VALUES ($1, $2, (SELECT coalesce(max(ord), 0) + 1 FROM exam_question WHERE bot_id = $2), $3, $4, $5, $6, $7) RETURNING *""",
            desk.id, desk.bot["id"], body.question, language, body.expect, say, body.source,
        )  # fmt: skip
    return _question_view(row)


@router.put("/exam/questions/{qid}")
async def change_question(qid: UUID, body: ExamQuestion, app: App, desk: AgentDesk) -> dict[str, Any]:
    say, language = await _tidy(app, desk, body)
    row = await app.db.fetchrow(
        """UPDATE exam_question SET question = $3, language = $4, expect = $5, must_say = $6, source_no = $7
           WHERE id = $1 AND bot_id = $2 RETURNING *""",
        qid, desk.bot["id"], body.question, language, body.expect, say, body.source,
    )  # fmt: skip
    if row is None:
        raise NotFound("This question")
    return _question_view(row)


@router.delete("/exam/questions/{qid}")
async def remove_question(qid: UUID, app: App, desk: AgentDesk) -> dict[str, Any]:
    if (
        await app.db.fetchval(
            "DELETE FROM exam_question WHERE id = $1 AND bot_id = $2 RETURNING id", qid, desk.bot["id"]
        )
        is None
    ):
        raise NotFound("This question")
    return {"ok": True}
