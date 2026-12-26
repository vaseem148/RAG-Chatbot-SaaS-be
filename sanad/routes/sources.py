"""The knowledge of a bot: files, websites, written answers, and the pages they are shown from."""

from typing import Any
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Query, Response, UploadFile
from pydantic import Field

from sanad import knowledge
from sanad.core.db import Row
from sanad.core.errors import AppError, Invalid, NotFound
from sanad.core.events import publish
from sanad.routes.deps import AdminDesk, AgentDesk, App, Body, Desk, ViewDesk, audit

router = APIRouter(prefix="/ws/{wid}/bots/{bid}", tags=["knowledge"])

# Pictures and files are stored under the hash of their content, so they never change.
KEEP = {"Cache-Control": "private, max-age=31536000, immutable"}


async def source_of(app: App, desk: Desk, no: int) -> Row:
    row = await app.db.fetchrow("SELECT * FROM source WHERE bot_id = $1 AND no = $2", desk.bot["id"], no)
    if row is None:
        raise NotFound("This source")
    return row


def source_view(s: Row) -> dict[str, Any]:
    return {
        "no": s["no"], "id": s["id"], "kind": s["kind"], "title": s["title"], "fileName": s["file_name"], "url": s["url"], "size": s["size"],
        "language": s["language"], "openToVisitors": s["open_to_visitors"], "status": s["status"], "progress": s["progress"], "note": s["error"],
        "version": s["version"], "pages": s["pages"], "sentences": s["sentences"], "passages": s["passages"], "muted": s["muted"],
        "refreshDays": s["refresh_days"], "addedAt": s["created_at"], "readAt": s["read_at"],
    }  # fmt: skip


@router.get("/sources")
async def all_sources(app: App, desk: ViewDesk) -> list[dict[str, Any]]:
    rows = await app.db.fetch(
        """SELECT s.*, a.name AS by,
             (SELECT count(DISTINCT m.id) FROM message m CROSS JOIN LATERAL jsonb_array_elements(m.citations) x
              WHERE m.workspace_id = s.workspace_id AND m.bot_id = s.bot_id AND m.role = 'bot' AND m.outcome <> 'unknown'
                AND m.created_at > now() - interval '30 days' AND (x ->> 'src')::int = s.no) AS used
           FROM source s LEFT JOIN account a ON a.id = s.added_by WHERE s.bot_id = $1 ORDER BY s.no DESC""",
        desk.bot["id"],
    )
    return [source_view(r) | {"addedBy": r["by"], "used": r["used"]} for r in rows]


@router.post("/sources", status_code=201)
async def upload(file: UploadFile, app: App, desk: AdminDesk) -> dict[str, Any]:
    app.limiter.hit(f"upload:{desk.id}", capacity=60, per_seconds=60)
    limit = app.settings.max_upload_mb * 1024 * 1024
    data = await file.read(limit + 1)
    source_id = await knowledge.add_file(app, desk.bot, file.filename or "file", data, desk.me.id)
    async with app.db.transaction() as conn:
        await audit(conn, desk, "Added a file", file.filename or "")
    return {"no": await app.db.fetchval("SELECT no FROM source WHERE id = $1", source_id)}


class NewSite(Body):
    url: str = Field(min_length=3, max_length=2000)
    refresh_days: int | None = Field(default=None, ge=1, le=90)


@router.post("/sources/site", status_code=201)
async def add_site(body: NewSite, app: App, desk: AdminDesk) -> dict[str, Any]:
    app.limiter.hit(f"site:{desk.id}", capacity=10, per_seconds=60)
    source_id = await knowledge.add_site(app, desk.bot, body.url, desk.me.id, body.refresh_days)
    async with app.db.transaction() as conn:
        await audit(conn, desk, "Added a website", body.url)
    return {"no": await app.db.fetchval("SELECT no FROM source WHERE id = $1", source_id)}


@router.get("/sources/{no}")
async def one(no: int, app: App, desk: ViewDesk) -> dict[str, Any]:
    row = await source_of(app, desk, no)
    pages = await app.db.fetch(
        "SELECT no, title, url, image_sha IS NOT NULL AS picture FROM source_page WHERE source_id = $1 ORDER BY no",
        row["id"],
    )
    return source_view(row) | {
        "list": [{"no": p["no"], "title": p["title"], "url": p["url"], "picture": p["picture"]} for p in pages]
    }


class SourceChanges(Body):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    open_to_visitors: bool | None = None
    refresh_days: int | None = Field(default=None, ge=1, le=90)


@router.patch("/sources/{no}")
async def change(no: int, body: SourceChanges, app: App, desk: AdminDesk) -> dict[str, Any]:
    row = await source_of(app, desk, no)
    sent = body.model_dump(exclude_unset=True)
    if any(sent.get(k, 0) is None for k in ("title", "open_to_visitors")):
        raise Invalid("This cannot be empty.")
    if "refresh_days" in sent and row["kind"] != "site":
        raise Invalid("Only websites can be read again on a timetable.")
    async with app.db.transaction() as conn:
        for name, value in sent.items():
            await conn.execute(f"UPDATE source SET {name} = $2 WHERE id = $1", row["id"], value)
        if "open_to_visitors" in sent:
            await audit(
                conn,
                desk,
                "Opened a source to visitors" if sent["open_to_visitors"] else "Closed a source to visitors",
                row["title"],
            )
        await publish(conn, desk.id, "source", id=row["id"])
    return source_view(await source_of(app, desk, no))


@router.delete("/sources/{no}")
async def remove(no: int, app: App, desk: AdminDesk) -> dict[str, Any]:
    row = await source_of(app, desk, no)
    async with app.db.transaction() as conn:
        await knowledge.delete_source(conn, row)
        await audit(conn, desk, "Deleted a source", row["title"])
    app.jobs.wake()
    return {"ok": True}


@router.post("/sources/{no}/again")
async def read_again(no: int, app: App, desk: AdminDesk) -> dict[str, Any]:
    app.limiter.hit(f"again:{desk.id}", capacity=20, per_seconds=60)
    row = await source_of(app, desk, no)
    async with app.db.transaction() as conn:
        await knowledge.read_again(conn, row["id"], desk.id)
    app.jobs.wake()
    return {"ok": True}


def numbers_of(text: str) -> list[int]:
    return [int(n) for n in text.split(",") if n.strip().isdigit()][:60]


def words_of(text: str) -> tuple[int, int, int] | None:
    found = numbers_of(text)
    return (found[0], found[1], found[2]) if len(found) == 3 else None


@router.get("/sources/{no}/pages/{page}")
async def page_view(no: int, page: int, app: App, desk: ViewDesk, s: str = "", w: str = "") -> dict[str, Any]:
    """`s`: the numbers of the sentences to mark. `w`: a sentence and the first and last letter of the exact words."""
    return await knowledge.page_view(app.db, await source_of(app, desk, no), page, numbers_of(s), words=words_of(w))


@router.get("/sources/{no}/pages/{page}/picture")
async def picture(no: int, page: int, app: App, desk: ViewDesk) -> Response:
    row = await source_of(app, desk, no)
    return await picture_of(app, row["id"], page)


async def picture_of(app: App, source_id: UUID, page: int) -> Response:
    data = await app.db.fetchval(
        "SELECT b.data FROM source_page p JOIN blob b ON b.sha = p.image_sha WHERE p.source_id = $1 AND p.no = $2",
        source_id,
        page,
    )
    if data is None:
        raise NotFound("This picture")
    return Response(data, media_type="image/webp", headers=KEEP)


@router.get("/sources/{no}/file")
async def download(no: int, app: App, desk: ViewDesk) -> Response:
    """Always as a download: a file that somebody uploaded never runs under our address."""
    row = await source_of(app, desk, no)
    blob = await app.db.fetchrow("SELECT media_type, data FROM blob WHERE sha = $1", row["file_sha"])
    if blob is None:
        raise NotFound("This file")
    headers = {
        "Content-Disposition": f"attachment; filename*=UTF-8''{quote(row['file_name'])}",
        "X-Content-Type-Options": "nosniff",
    }
    return Response(blob["data"], media_type="application/octet-stream", headers=headers)


class Mute(Body):
    sentence: int = Field(ge=1)
    outdated: bool


@router.post("/sources/{no}/outdated")
async def mark_outdated(no: int, body: Mute, app: App, desk: AgentDesk) -> dict[str, Any]:
    """The file stays as it is, but the bot does not use this sentence any more."""
    row = await source_of(app, desk, no)
    async with app.db.transaction() as conn:
        await mute(conn, row["id"], body.sentence, body.outdated)
        await audit(
            conn,
            desk,
            "Marked a sentence as outdated" if body.outdated else "Took a sentence back into use",
            row["title"],
        )
        await publish(conn, desk.id, "source", id=row["id"])
    return {"ok": True}


async def mute(conn: Any, source_id: UUID, sentence: int, outdated: bool) -> None:
    await conn.execute(
        """UPDATE source SET muted = CASE WHEN $3 THEN array_append(array_remove(muted, $2), $2) ELSE array_remove(muted, $2) END
           WHERE id = $1""",
        source_id, sentence, outdated,
    )  # fmt: skip


# --- Written answers -----------------------------------------------------------------------------


class Written(Body):
    question: str = Field(min_length=3, max_length=500)
    answer: str = Field(min_length=1, max_length=4000)


def _written_view(r: Row) -> dict[str, Any]:
    return {
        "id": r["id"],
        "question": r["question"],
        "answer": r["answer"],
        "by": r["by"],
        "createdAt": r["created_at"],
        "updatedAt": r["updated_at"],
    }


@router.get("/answers")
async def written(app: App, desk: ViewDesk) -> list[dict[str, Any]]:
    rows = await app.db.fetch(
        """SELECT q.*, a.name AS by FROM qa q JOIN source s ON s.id = q.source_id LEFT JOIN account a ON a.id = q.written_by
           WHERE s.bot_id = $1 ORDER BY q.created_at DESC""",
        desk.bot["id"],
    )
    return [_written_view(r) for r in rows]


@router.post("/answers", status_code=201)
async def write(body: Written, app: App, desk: AgentDesk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        if await conn.fetchval("SELECT count(*) FROM qa WHERE workspace_id = $1", desk.id) >= 2_000:
            raise AppError("LIMIT_REACHED", "There can be up to 2,000 written answers.", 402)
        qa_id = await knowledge.write_answer(conn, desk.bot, body.question, body.answer, desk.me.id)
        await audit(conn, desk, "Wrote an answer", body.question)
    app.jobs.wake()
    return {"id": qa_id}


async def _of_bot(conn: Any, desk: Desk, qa_id: UUID) -> Row:
    row: Row | None = await conn.fetchrow(
        "SELECT q.* FROM qa q JOIN source s ON s.id = q.source_id WHERE q.id = $1 AND s.bot_id = $2",
        qa_id,
        desk.bot["id"],
    )
    if row is None:
        raise NotFound("This answer")
    return row


@router.patch("/answers/{qa_id}")
async def rewrite(qa_id: UUID, body: Written, app: App, desk: AgentDesk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        row = await _of_bot(conn, desk, qa_id)
        await conn.execute(
            "UPDATE qa SET question = $2, answer = $3, updated_at = now() WHERE id = $1",
            qa_id,
            body.question,
            body.answer,
        )
        await knowledge.read_again(conn, row["source_id"], desk.id)
        await audit(conn, desk, "Changed an answer", body.question)
    app.jobs.wake()
    return {"ok": True}


@router.delete("/answers/{qa_id}")
async def unwrite(qa_id: UUID, app: App, desk: AgentDesk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        row = await _of_bot(conn, desk, qa_id)
        await conn.execute("DELETE FROM qa WHERE id = $1", qa_id)
        if await conn.fetchval("SELECT count(*) FROM qa WHERE source_id = $1", row["source_id"]):
            await knowledge.read_again(conn, row["source_id"], desk.id)
        else:
            source: Any = await conn.fetchrow("SELECT * FROM source WHERE id = $1", row["source_id"])
            await knowledge.delete_source(conn, source)
        await audit(conn, desk, "Deleted an answer", row["question"])
    app.jobs.wake()
    return {"ok": True}


@router.get("/sources/{no}/passages")
async def passages(no: int, app: App, desk: ViewDesk, page: int = Query(default=1, ge=1)) -> list[dict[str, Any]]:
    """How the source was cut into pieces for the search."""
    row = await source_of(app, desk, no)
    rows = await app.db.fetch(
        "SELECT ord, page_no, heading, text, words FROM passage WHERE source_id = $1 AND live AND page_no = $2 ORDER BY ord",
        row["id"],
        page,
    )
    return [
        {"ord": r["ord"], "page": r["page_no"], "heading": r["heading"], "text": r["text"], "words": r["words"]}
        for r in rows
    ]
