"""The inbox: conversations with visitors, and people who step in."""

import csv
import io
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query, Response
from pydantic import Field

from sanad import chat
from sanad.core.db import Conn, Row
from sanad.core.errors import Invalid, NotFound
from sanad.core.events import publish
from sanad.routes.deps import AdminDesk, AgentDesk, App, Body, Desk, ViewDesk, audit

router = APIRouter(prefix="/ws/{wid}/bots/{bid}", tags=["inbox"])

Show = Literal["all", "waiting", "mine", "unknown", "bad", "closed"]

_SHOW = {
    "all": "true", "waiting": "c.status IN ('waiting', 'person')", "mine": "c.assigned_to = $5 AND c.status <> 'closed'",
    "unknown": "c.unknowns > 0", "bad": "c.rating = -1", "closed": "c.status = 'closed'",
}  # fmt: skip


def talk_view(c: Row) -> dict[str, Any]:
    return {
        "id": c["id"], "no": c["no"], "channel": c["channel"], "status": c["status"], "name": c["visitor_name"], "email": c["visitor_email"],
        "origin": c["origin"], "pageUrl": c["page_url"], "language": c["language"], "subject": c["subject"], "questions": c["questions"],
        "unknowns": c["unknowns"], "rating": c["rating"], "unread": c["unread"], "waitingSince": c["waiting_since"],
        "createdAt": c["created_at"], "lastAt": c["last_message_at"], "assignedTo": c["assigned_to"],
    }  # fmt: skip


@router.get("/conversations")
async def conversations(
    app: App,
    desk: ViewDesk,
    show: Show = "all",
    q: str = Query(default="", max_length=100),
    language: str = Query(default="", max_length=5),
    before: datetime | None = None,
) -> dict[str, Any]:
    like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%" if q.strip() else ""
    rows = await app.db.fetch(
        f"""SELECT c.*, a.name AS person, l.text AS last_text, l.role AS last_role FROM conversation c
              LEFT JOIN account a ON a.id = c.assigned_to
              LEFT JOIN LATERAL (SELECT text, role FROM message m WHERE m.conversation_id = c.id AND role <> 'note' ORDER BY seq DESC LIMIT 1) l ON true
            WHERE c.workspace_id = $1 AND c.bot_id = $2 AND c.channel <> 'playground' AND ($3::timestamptz IS NULL OR c.last_message_at < $3)
              AND ($4 = '' OR c.subject ILIKE $4 OR c.visitor_name ILIKE $4 OR c.visitor_email ILIKE $4
                   OR EXISTS (SELECT 1 FROM message m WHERE m.conversation_id = c.id AND m.text ILIKE $4))
              AND ($5::uuid IS NOT NULL) AND ($6 = '' OR c.language = $6) AND {_SHOW[show]}
            ORDER BY c.last_message_at DESC LIMIT 41""",
        desk.id, desk.bot["id"], before, like, desk.me.id, language,
    )  # fmt: skip
    items = [
        talk_view(r) | {"person": r["person"], "lastText": (r["last_text"] or "")[:160], "lastRole": r["last_role"]}
        for r in rows[:40]
    ]
    counts = await app.db.fetchrow(
        """SELECT count(*) FILTER (WHERE status IN ('waiting', 'person')) AS waiting, count(*) FILTER (WHERE unread) AS unread,
                  count(*) FILTER (WHERE assigned_to = $3 AND status <> 'closed') AS mine
           FROM conversation WHERE workspace_id = $1 AND bot_id = $2 AND channel <> 'playground'""",
        desk.id, desk.bot["id"], desk.me.id,
    )  # fmt: skip
    return {"items": items, "next": items[-1]["lastAt"] if len(rows) > 40 else None, "counts": dict(counts or {})}


@router.get("/conversations.csv")
async def export(app: App, desk: AdminDesk, days: int = Query(default=30, ge=1, le=365)) -> Response:
    rows = await app.db.fetch(
        """SELECT c.no, c.created_at, c.language, c.page_url, m.seq, m.role, m.outcome, m.rating, m.text
           FROM conversation c JOIN message m ON m.conversation_id = c.id
           WHERE c.workspace_id = $1 AND c.bot_id = $2 AND c.channel <> 'playground' AND m.role <> 'note'
             AND c.created_at > now() - make_interval(days => $3) ORDER BY c.no, m.seq LIMIT 50000""",
        desk.id, desk.bot["id"], days,
    )  # fmt: skip
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["conversation", "started", "language", "page", "message", "from", "outcome", "rating", "text"])
    for r in rows:
        writer.writerow([r["no"], r["created_at"].isoformat(timespec="seconds"), r["language"], _cell(r["page_url"]), r["seq"], r["role"],
                         r["outcome"] or "", r["rating"] or "", _cell(r["text"])])  # fmt: skip
    async with app.db.transaction() as conn:
        await audit(conn, desk, "Exported conversations", f"{days} days")
    headers = {"Content-Disposition": 'attachment; filename="conversations.csv"'}
    return Response("\ufeff" + out.getvalue(), media_type="text/csv; charset=utf-8", headers=headers)


def _cell(text: str) -> str:
    """A visitor could write a formula. Spreadsheets run cells that begin with these characters."""
    return f"'{text}" if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


async def _talk(conn: Any, desk: Desk, cid: UUID, *, lock: bool = False) -> Row:
    row: Row | None = await conn.fetchrow(
        "SELECT * FROM conversation WHERE id = $1 AND workspace_id = $2 AND bot_id = $3" + (" FOR UPDATE" if lock else ""),
        cid, desk.id, desk.bot["id"],
    )  # fmt: skip
    if row is None:
        raise NotFound("This conversation")
    return row


@router.get("/conversations/{cid}")
async def one(cid: UUID, app: App, desk: ViewDesk) -> dict[str, Any]:
    row = await _talk(app.db, desk, cid)
    if row["unread"] and row["status"] != "waiting" and desk.may("agent"):
        async with app.db.transaction() as conn:
            await conn.execute("UPDATE conversation SET unread = false WHERE id = $1", cid)
            await publish(conn, desk.id, "conversation", id=cid)
    messages = await app.db.fetch("SELECT * FROM message WHERE conversation_id = $1 ORDER BY seq", cid)
    person = await app.db.fetchval("SELECT name FROM account WHERE id = $1", row["assigned_to"])
    others = 0
    if row["visitor_hash"]:
        others = await app.db.fetchval(
            "SELECT count(*) - 1 FROM conversation WHERE bot_id = $1 AND visitor_hash = $2",
            desk.bot["id"],
            row["visitor_hash"],
        )
    return talk_view(row) | {
        "person": person, "earlier": others, "messages": [chat.message_view(m, inside=True) for m in messages],
        "visitorHere": app.hub.watchers(cid) > 0,
    }  # fmt: skip


@router.get("/messages/{mid}/trace")
async def trace(mid: UUID, app: App, desk: ViewDesk) -> dict[str, Any]:
    row = await app.db.fetchrow(
        "SELECT trace FROM message WHERE id = $1 AND workspace_id = $2 AND bot_id = $3", mid, desk.id, desk.bot["id"]
    )
    if row is None or row["trace"] is None:
        raise NotFound("This trace")
    found: dict[str, Any] = row["trace"]
    return found


class Reply(Body):
    text: str = Field(min_length=1, max_length=4000)
    note: bool = False


@router.post("/conversations/{cid}/messages", status_code=201)
async def reply(cid: UUID, body: Reply, app: App, desk: AgentDesk) -> dict[str, Any]:
    """Whoever answers takes the conversation over. A note is only for the team."""
    async with app.db.transaction() as conn:
        row = await _talk(conn, desk, cid, lock=True)
        if not body.note and (row["status"] != "person" or row["assigned_to"] != desk.me.id):
            await _take(conn, desk, row)
        message = await chat.add_message(
            conn, cid, "note" if body.note else "person", body.text, language=row["language"], author_id=desk.me.id, author_name=desk.me.name,
            writer=None if body.note else "person",
        )  # fmt: skip
    return chat.message_view(message, inside=True)


async def _take(conn: Conn, desk: Desk, row: Row) -> None:
    await chat.set_status(conn, row, "person", who=desk.me.id, name=desk.me.name.split(" ")[0])


class NewStatus(Body):
    status: Literal["person", "bot", "closed"]


@router.post("/conversations/{cid}/status")
async def status(cid: UUID, body: NewStatus, app: App, desk: AgentDesk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        row = await _talk(conn, desk, cid, lock=True)
        if row["channel"] != "widget" and body.status == "person":
            raise Invalid("Nobody waits on the other side of this conversation.")
        await chat.set_status(conn, row, body.status, who=desk.me.id, name=desk.me.name.split(" ")[0])
    return {"ok": True}


@router.delete("/conversations/{cid}")
async def remove(cid: UUID, app: App, desk: AdminDesk) -> dict[str, Any]:
    """For a visitor who asks to be forgotten."""
    async with app.db.transaction() as conn:
        row = await _talk(conn, desk, cid, lock=True)
        await conn.execute("DELETE FROM gap_question WHERE conversation_id = $1", cid)
        await conn.execute("DELETE FROM conversation WHERE id = $1", cid)
        await audit(conn, desk, "Deleted a conversation", f"No. {row['no']}")
        await publish(conn, desk.id, "conversation", id=cid, deleted=True)
    return {"ok": True}
