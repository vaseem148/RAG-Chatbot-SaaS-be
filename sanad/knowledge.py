"""Sources: adding them, reading them, keeping them fresh.

A source is read in the background: `waiting` -> `reading` (a separate process opens the file, or the
crawler loads the website) -> `learning` (vectors are computed) -> `ready`. New passages stay hidden
until all of them are there and then replace the old ones in one transaction, so a visitor never gets
half a document.
"""

import asyncio
import hashlib
import json
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import structlog

from sanad import conflicts, exams, plans, webhooks
from sanad.core.config import ROOT
from sanad.core.db import Conn, Row
from sanad.core.errors import AppError, Invalid, NotFound
from sanad.core.events import publish
from sanad.core.jobs import Job, enqueue
from sanad.engine import lang
from sanad.engine.passages import Prepared, prepare, search_lexemes
from sanad.engine.text import clean, tsvector
from sanad.reading.crawl import read_site
from sanad.reading.document import Block, CannotRead, Document, Page
from sanad.services import Services

log = structlog.get_logger("knowledge")

KINDS = {
    ".pdf": "pdf", ".docx": "docx", ".html": "html", ".htm": "html", ".md": "md", ".markdown": "md", ".txt": "txt",
    ".csv": "sheet", ".tsv": "sheet", ".xlsx": "sheet",
}  # fmt: skip
MEDIA_TYPES = {
    "pdf": "application/pdf", "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "html": "text/plain; charset=utf-8", "md": "text/plain; charset=utf-8", "txt": "text/plain; charset=utf-8",
    "sheet": "application/octet-stream",
}  # fmt: skip


async def store_blob(conn: Conn, data: bytes, media_type: str) -> str:
    sha = hashlib.sha256(data).hexdigest()
    await conn.execute(
        "INSERT INTO blob (sha, media_type, size, data) VALUES ($1, $2, $3, $4) ON CONFLICT (sha) DO NOTHING",
        sha, media_type, len(data), data,
    )  # fmt: skip
    return sha


async def _next_no(conn: Conn, workspace_id: UUID) -> int:
    return int(
        await conn.fetchval(
            "UPDATE workspace SET source_no = source_no + 1 WHERE id = $1 RETURNING source_no", workspace_id
        )
    )


def kind_of(file_name: str) -> str:
    kind = KINDS.get(Path(file_name).suffix.lower())
    if kind is None:
        raise Invalid(
            "Sanad reads PDF, Word (.docx), Excel (.xlsx), CSV, Markdown, HTML and text files.", "UNKNOWN_FILE_TYPE"
        )
    return kind


async def add_file(app: Services, bot: Row, file_name: str, data: bytes, account_id: UUID | None) -> UUID:
    name = Path(file_name.replace("\\", "/")).name[:200] or "file"
    kind = kind_of(name)
    if not data:
        raise Invalid("This file is empty.")
    if len(data) > app.settings.max_upload_mb * 1024 * 1024:
        raise AppError("TOO_LARGE", f"Files can have up to {app.settings.max_upload_mb} MB.", 413)
    if kind == "pdf" and b"%PDF" not in data[:1024]:
        raise Invalid("This file is called .pdf, but it is not a PDF.", "UNKNOWN_FILE_TYPE")
    if kind == "docx" and data[:2] != b"PK":
        raise Invalid("This is an old Word file. Save it as .docx and add it again.", "UNKNOWN_FILE_TYPE")
    async with app.db.transaction() as conn:
        await plans.require(conn, bot["workspace_id"], "sources")
        sha = await store_blob(conn, data, MEDIA_TYPES[kind])
        twin = await conn.fetchrow("SELECT no, title FROM source WHERE bot_id = $1 AND file_sha = $2", bot["id"], sha)
        if twin is not None:
            raise AppError("ALREADY_THERE", f"This file is already there: {twin['title']}.", 409, {"no": twin["no"]})
        title = clean(Path(name).stem.replace("_", " ").replace("-", " ")) or name
        source_id: UUID = await conn.fetchval(
            """INSERT INTO source (workspace_id, bot_id, no, kind, title, file_name, file_sha, size, added_by)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING id""",
            bot["workspace_id"], bot["id"], await _next_no(conn, bot["workspace_id"]), kind, title, name, sha,
            len(data), account_id,
        )  # fmt: skip
        await _queue(conn, source_id, bot["workspace_id"])
    app.jobs.wake()
    return source_id


async def add_site(app: Services, bot: Row, url: str, account_id: UUID | None, refresh_days: int | None = None) -> UUID:
    from sanad.core.fetch import parse_target

    url = url.strip()
    if "://" not in url:
        url = f"https://{url}"
    target = parse_target(url, private=app.settings.private_urls)
    async with app.db.transaction() as conn:
        await plans.require(conn, bot["workspace_id"], "sources")
        twin = await conn.fetchval("SELECT no FROM source WHERE bot_id = $1 AND url = $2", bot["id"], target.url)
        if twin is not None:
            raise AppError("ALREADY_THERE", "This website is already there.", 409, {"no": twin})
        source_id: UUID = await conn.fetchval(
            """INSERT INTO source (workspace_id, bot_id, no, kind, title, url, added_by, refresh_days)
               VALUES ($1, $2, $3, 'site', $4, $5, $6, $7) RETURNING id""",
            bot["workspace_id"], bot["id"], await _next_no(conn, bot["workspace_id"]), target.host, target.url,
            account_id, refresh_days,
        )  # fmt: skip
        await _queue(conn, source_id, bot["workspace_id"])
    app.jobs.wake()
    return source_id


async def answers_source(conn: Conn, bot: Row, account_id: UUID | None) -> UUID:
    """The source that holds the answers people wrote themselves. Each bot has at most one."""
    found: UUID | None = await conn.fetchval("SELECT id FROM source WHERE bot_id = $1 AND kind = 'qa'", bot["id"])
    if found is not None:
        return found
    await plans.require(conn, bot["workspace_id"], "sources")
    created: UUID = await conn.fetchval(
        """INSERT INTO source (workspace_id, bot_id, no, kind, title, added_by)
           VALUES ($1, $2, $3, 'qa', 'Answers by your team', $4) RETURNING id""",
        bot["workspace_id"], bot["id"], await _next_no(conn, bot["workspace_id"]), account_id,
    )  # fmt: skip
    return created


async def write_answer(conn: Conn, bot: Row, question: str, answer: str, account_id: UUID | None) -> UUID:
    source_id = await answers_source(conn, bot, account_id)
    qa_id: UUID = await conn.fetchval(
        "INSERT INTO qa (workspace_id, source_id, question, answer, written_by) VALUES ($1, $2, $3, $4, $5) RETURNING id",
        bot["workspace_id"], source_id, question.strip(), answer.strip(), account_id,
    )  # fmt: skip
    await _queue(conn, source_id, bot["workspace_id"])
    return qa_id


async def read_again(conn: Conn, source_id: UUID, workspace_id: UUID) -> None:
    await _queue(conn, source_id, workspace_id)


async def _queue(conn: Conn, source_id: UUID, workspace_id: UUID) -> None:
    await conn.execute(
        """UPDATE source SET error = NULL, progress = 0,
                  status = CASE WHEN status IN ('reading', 'learning') THEN status ELSE 'waiting' END WHERE id = $1""",
        source_id,
    )
    # A job that still waits will see this change. One that already runs may have passed it.
    waiting = await conn.fetchval(
        "SELECT 1 FROM job WHERE kind = 'read_source' AND status = 'queued' AND payload ->> 'source' = $1",
        str(source_id),
    )
    if not waiting:
        await enqueue(conn, "read_source", {"source": str(source_id)}, max_attempts=3)
    await publish(conn, workspace_id, "source", id=source_id)


async def delete_source(conn: Conn, source: Row) -> None:
    await conn.execute(
        "DELETE FROM conflict WHERE bot_id = $1 AND (a_source = $2 OR b_source = $2)", source["bot_id"], source["no"]
    )
    await conn.execute("DELETE FROM source WHERE id = $1", source["id"])
    await publish(conn, source["workspace_id"], "source", id=source["id"], deleted=True)


# --- The job -------------------------------------------------------------------------------------


async def read_source(app: Services, job: Job) -> None:
    """One at a time per source: a second change waits until the first one has been read."""
    source_id = UUID(job.payload["source"])
    async with app.db.connection() as conn:
        await conn.execute("SELECT pg_advisory_lock(hashtextextended($1, 0))", str(source_id), timeout=900)
        try:
            await _read_source(app, job, source_id)
        finally:
            await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", str(source_id))


async def _read_source(app: Services, job: Job, source_id: UUID) -> None:
    source = await app.db.fetchrow("SELECT * FROM source WHERE id = $1", source_id)
    if source is None:
        return
    if not app.models.ready:
        raise AppError("MODELS_LOADING", "The models are still loading.", 503)  # the queue tries again
    try:
        await _status(app, source, "reading", 0.02)
        document, images = await _read(app, source)
        prepared = await asyncio.to_thread(prepare, document, kind=source["kind"])
        plan = plans.PLANS[await app.db.fetchval("SELECT plan FROM workspace WHERE id = $1", source["workspace_id"])]
        others = await app.db.fetchval(
            "SELECT count(*) FROM passage WHERE bot_id = $1 AND live AND source_id <> $2", source["bot_id"], source_id
        )
        if others + len(prepared.passages) > plan.passages:
            raise CannotRead(f"This is more text than the {plan.name} plan includes for one bot.")
        await _status(app, source, "learning", 0.1)
        await _learn(app, source, document, prepared, images)
    except (CannotRead, AppError) as exc:
        message = exc.message if isinstance(exc, AppError) else str(exc)
        async with app.db.transaction() as conn:
            # The old version, if there is one, keeps answering.
            await conn.execute("UPDATE source SET status = 'failed', error = $2 WHERE id = $1", source_id, message)
            await publish(conn, source["workspace_id"], "source", id=source_id)
            await webhooks.emit(
                conn,
                source["workspace_id"],
                "source.failed",
                {"source": source["no"], "title": source["title"], "reason": message},
            )
        log.info("source_failed", kind=source["kind"], reason=message)
        return
    except Exception:
        if job.last_attempt:
            await app.db.execute(
                "UPDATE source SET status = 'failed', error = 'Something went wrong while reading. Please try again.' WHERE id = $1",
                source_id,
            )
        raise
    await conflicts.look_for(app, source["bot_id"], source["no"])
    async with app.db.transaction() as conn:
        await exams.after_change(conn, source["bot_id"])


async def _status(app: Services, source: Row, status: str, progress: float) -> None:
    async with app.db.transaction() as conn:
        await conn.execute(
            "UPDATE source SET status = $2, progress = $3, error = NULL WHERE id = $1", source["id"], status, progress
        )
        await publish(
            conn, source["workspace_id"], "source", id=source["id"], status=status, progress=round(progress, 3)
        )


async def _read(app: Services, source: Row) -> tuple[Document, dict[str, bytes]]:
    if source["kind"] == "qa":
        rows = await app.db.fetch(
            "SELECT question, answer FROM qa WHERE source_id = $1 ORDER BY created_at, id", source["id"]
        )
        pages = [Page([Block("p", clean(r["answer"]))], title=r["question"]) for r in rows]
        return Document(source["title"], pages), {}
    if source["kind"] == "site":
        plan = plans.PLANS[await app.db.fetchval("SELECT plan FROM workspace WHERE id = $1", source["workspace_id"])]

        async def progress(done: int, known: int) -> None:
            await _status(app, source, "reading", 0.02 + 0.08 * done / max(1, known))

        return await read_site(source["url"], app.fetcher, limit=plan.site_pages, progress=progress), {}
    data = await app.db.fetchval("SELECT data FROM blob WHERE sha = $1", source["file_sha"])
    return await read_file(app, source["kind"], source["file_name"], data)


async def read_file(app: Services, kind: str, file_name: str, data: bytes) -> tuple[Document, dict[str, bytes]]:
    """Open a file in a process of its own, with a time limit."""
    with tempfile.TemporaryDirectory(prefix="sanad-", ignore_cleanup_errors=True) as folder:
        path = Path(folder) / f"file{Path(file_name).suffix.lower()}"
        await asyncio.to_thread(path.write_bytes, data)
        title = clean(Path(file_name).stem.replace("_", " ").replace("-", " "))
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "sanad.reading.worker", kind, str(path), folder, title, str(app.settings.max_pages),
            cwd=ROOT, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        )  # fmt: skip
        try:
            _, errors = await asyncio.wait_for(process.communicate(), app.settings.read_timeout_seconds)
        except TimeoutError:
            process.kill()
            await process.wait()
            raise CannotRead("Reading this file took too long. Try to split it.") from None
        result_file = Path(folder) / "document.json"
        if not result_file.exists():
            log.warning(
                "reader_crashed", kind=kind, code=process.returncode, error=errors[-600:].decode("utf-8", "replace")
            )
            raise CannotRead("This file could not be read. It may be damaged.")

        def load() -> tuple[dict[str, Any], dict[str, bytes]]:
            result = json.loads(result_file.read_text(encoding="utf-8"))
            return result, {p.name: p.read_bytes() for p in Path(folder).glob("page-*.webp")}

        result, images = await asyncio.to_thread(load)
    if not result["ok"]:
        raise CannotRead(result["error"])
    return Document.from_json(result["document"]), images


async def _learn(app: Services, source: Row, document: Document, prepared: Prepared, images: dict[str, bytes]) -> None:
    """Compute the vectors in small steps (the page shows the progress), then switch over."""
    texts = [f"{p.heading}\n{p.text}" for p in prepared.passages]
    vectors: list[Any] = []
    for at in range(0, len(texts), 16):
        vectors.extend(await app.models.embed_passages(texts[at : at + 16]))
        await _status(app, source, "learning", 0.1 + 0.85 * min(1.0, (at + 16) / len(texts)))
    version = source["version"] + 1
    language = lang.detect(" ".join(p.text for p in prepared.passages[:30])[:4000])
    async with app.db.transaction() as conn:
        shas = {name: await store_blob(conn, data, "image/webp") for name, data in images.items()}
        locked = await conn.fetchrow("SELECT version FROM source WHERE id = $1 FOR UPDATE", source["id"])
        if locked is None:  # deleted in the meantime
            return
        muted = await _still_muted(conn, source, prepared)
        await conn.execute("DELETE FROM passage WHERE source_id = $1", source["id"])
        await conn.execute("DELETE FROM source_page WHERE source_id = $1", source["id"])
        await conn.executemany(
            """INSERT INTO source_page (source_id, no, workspace_id, title, url, width, height, image_sha, blocks, marks)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
            [(source["id"], p.no, source["workspace_id"], p.title, p.url, p.width, p.height,
              shas.get(p.image or ""), p.blocks, p.marks) for p in prepared.pages],
        )  # fmt: skip
        await conn.executemany(
            """INSERT INTO passage (id, workspace_id, bot_id, source_id, version, live, ord, page_no, heading, sentences,
                                    text, words, lexemes, embedding)
               VALUES ($1, $2, $3, $4, $5, true, $6, $7, $8, $9, $10, $11, $12::text::tsvector, $13)""",
            [_passage_row(source, version, p, v) for p, v in zip(prepared.passages, vectors, strict=True)],
        )
        # The person who added it may have given it a name of their own.
        automatic = source["version"] == 0 and source["kind"] != "qa"
        await conn.execute(
            """UPDATE source SET status = 'ready', progress = 1, error = $2, version = $3, language = $4, read_at = now(),
                      pages = $5, sentences = $6, passages = $7, words = $8, muted = $9,
                      title = CASE WHEN $10 THEN $11 ELSE title END
               WHERE id = $1""",
            source["id"], " ".join(document.notes) or None, version, language, len(prepared.pages), prepared.sentences,
            len(prepared.passages), prepared.words, muted, automatic, document.title[:200] or source["title"],
        )  # fmt: skip
        await publish(conn, source["workspace_id"], "source", id=source["id"], status="ready", progress=1)


def _passage_row(source: Row, version: int, passage: Any, vector: Any) -> tuple[Any, ...]:
    stems = search_lexemes(passage)
    return (uuid4(), source["workspace_id"], source["bot_id"], source["id"], version, passage.ord, passage.page_no,
            passage.heading, passage.sentences, passage.text, max(1, len(stems)), tsvector(stems), vector)  # fmt: skip


async def _still_muted(conn: Conn, source: Row, prepared: Prepared) -> list[int]:
    """Sentences that were marked as outdated stay marked when they are still there, word for word."""
    old = await conn.fetch(
        """SELECT s ->> 't' AS text FROM passage p, jsonb_array_elements(p.sentences) AS s
           WHERE p.source_id = $1 AND (s ->> 'n')::int = ANY ($2::int[])""",
        source["id"], source["muted"],
    )  # fmt: skip
    texts = {r["text"] for r in old}
    return [s["n"] for p in prepared.passages for s in p.sentences if s["t"] in texts] if texts else []


# --- Reading back --------------------------------------------------------------------------------


async def page_view(
    conn: Any, source: Row, page_no: int, sentences: Sequence[int], *, words: tuple[int, int, int] | None = None
) -> dict[str, Any]:
    """One page for the viewer. For a PDF, the places of the cited sentences as rectangles."""
    page = await conn.fetchrow("SELECT * FROM source_page WHERE source_id = $1 AND no = $2", source["id"], page_no)
    if page is None:
        raise NotFound("This page")
    marks: list[dict[str, Any]] = []
    for number in sentences:
        boxes = (page["marks"] or {}).get(str(number), [])
        if boxes:
            exact = words is not None and words[0] == number
            inner = [b for b in boxes if exact and words is not None and b[0] < words[2] and b[1] > words[1]]
            marks.append({"n": number, "lines": _lines(boxes), "words": _lines(inner)})
    return {
        "no": page["no"], "title": page["title"], "url": page["url"], "blocks": page["blocks"] if page["image_sha"] is None else [],
        "picture": page["image_sha"] is not None, "ratio": (page["height"] / page["width"]) if page["width"] else None,
        "marks": marks,
    }  # fmt: skip


def _lines(boxes: Sequence[Sequence[int]]) -> list[list[int]]:
    """Join the boxes of words that stand on one line."""
    out: list[list[int]] = []
    for _, _, x0, y0, x1, y1 in boxes:
        last = out[-1] if out else None
        if last is not None and abs(last[1] - y0) < 0.5 * (y1 - y0) and -40 <= x0 - last[2] < 400:
            last[1], last[2], last[3] = min(last[1], y0), max(last[2], x1), max(last[3], y1)
        else:
            out.append([x0, y0, x1, y1])
    return out
