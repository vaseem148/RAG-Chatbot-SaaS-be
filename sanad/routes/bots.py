"""A bot: how it speaks, where it may stand, how it is doing, and the playground."""

import json
import re
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter, Query
from fastapi.responses import StreamingResponse
from pydantic import Field, field_validator

from sanad import chat, plans, reports
from sanad.core.db import Row
from sanad.core.errors import AppError, Invalid, NotFound
from sanad.core.events import sse
from sanad.routes.deps import Admin, AdminDesk, App, Body, ViewDesk, audit, origin_allowed, stream_answer, tidy_site
from sanad.workspaces import make_bot

router = APIRouter(prefix="/ws/{wid}/bots", tags=["bots"])


class NewBot(Body):
    name: str = Field(min_length=1, max_length=80)
    purpose: Literal["public", "internal"] = "public"


@router.post("", status_code=201)
async def create(body: NewBot, app: App, place: Admin) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        await plans.require(conn, place.id, "bots")
        row = await make_bot(conn, place.id, body.name, purpose=body.purpose, company=place.workspace["name"])
        await audit(conn, place, "Created a bot", body.name)
    return {"id": row["id"]}


def bot_view(b: Row) -> dict[str, Any]:
    return {
        "id": b["id"], "key": b["public_key"], "name": b["name"], "purpose": b["purpose"], "enabled": b["enabled"],
        "strictness": b["strictness"], "instructions": b["instructions"], "greeting": b["greeting"], "suggestions": b["suggestions"],
        "look": b["look"], "contact": b["contact"], "allowedSites": b["allowed_sites"], "examAuto": b["exam_auto"], "createdAt": b["created_at"],
    }  # fmt: skip


@router.get("/{bid}")
async def one(app: App, desk: ViewDesk) -> dict[str, Any]:
    sites = await app.db.fetch(
        "SELECT * FROM bot_site WHERE bot_id = $1 ORDER BY last_seen_at DESC LIMIT 30", desk.bot["id"]
    )
    return bot_view(desk.bot) | {
        "sites": [
            {
                "origin": s["origin"],
                "allowed": s["allowed"],
                "opens": s["opens"],
                "firstSeenAt": s["first_seen_at"],
                "lastSeenAt": s["last_seen_at"],
            }
            for s in sites
        ]
    }


class Look(Body):
    colour: str = Field(pattern=r"^#[0-9a-fA-F]{6}$")
    side: Literal["left", "right"] = "right"
    launcher: str = Field(default="", max_length=30)
    corners: Literal["sharp", "soft", "round"] = "soft"


class Hours(Body):
    days: list[int] = Field(max_length=7)
    from_: str = Field(alias="from", pattern=r"^([01]\d|2[0-3]):[0-5]\d$")
    to: str = Field(pattern=r"^(([01]\d|2[0-3]):[0-5]\d|24:00)$")

    @field_validator("days")
    @classmethod
    def _days(cls, value: list[int]) -> list[int]:
        if any(d not in range(7) for d in value):
            raise ValueError("Days are numbers from 0 (Monday) to 6 (Sunday).")
        return sorted(set(value))


class Contact(Body):
    company: str = Field(default="", max_length=80)
    person: bool = True
    hours: Hours | None = None


class BotChanges(Body):
    name: str | None = Field(default=None, min_length=1, max_length=80)
    enabled: bool | None = None
    strictness: Literal["careful", "balanced", "helpful"] | None = None
    instructions: str | None = Field(default=None, max_length=2000)
    greeting: str | None = Field(default=None, max_length=300)
    suggestions: list[str] | None = Field(default=None, max_length=6)
    look: Look | None = None
    contact: Contact | None = None
    allowed_sites: list[str] | None = Field(default=None, max_length=50)
    exam_auto: bool | None = None


_CHANGED = {
    "name": "name", "enabled": "on or off", "strictness": "how sure it has to be", "instructions": "instructions", "greeting": "greeting",
    "suggestions": "suggested questions", "look": "look", "contact": "contact", "allowed_sites": "allowed websites", "exam_auto": "automatic exam",
}  # fmt: skip


@router.patch("/{bid}")
async def change(body: BotChanges, app: App, desk: AdminDesk) -> dict[str, Any]:
    sent = {k: v for k, v in body.model_dump(exclude_unset=True, by_alias=False).items() if v is not None}
    if "look" in sent and body.look is not None:
        sent["look"] = body.look.model_dump()
    if body.contact is not None:
        sent["contact"] = json.loads(body.contact.model_dump_json(by_alias=True, exclude_none=True))
    if "suggestions" in sent:
        sent["suggestions"] = [s.strip()[:120] for s in sent["suggestions"] if s.strip()]
    if "allowed_sites" in sent:
        sites = [tidy_site(s) for s in sent["allowed_sites"] if s.strip()]
        if any(not re.fullmatch(r"(\*\.)?[a-z0-9.-]+(:\d+)?", s) for s in sites):
            raise Invalid("Write websites like shop.example or *.shop.example.")
        sent["allowed_sites"] = list(dict.fromkeys(sites))
    async with app.db.transaction() as conn:
        for name, value in sent.items():
            await conn.execute(f"UPDATE bot SET {name} = $2 WHERE id = $1", desk.bot["id"], value)
        if sent:
            if "allowed_sites" in sent:
                await conn.execute("DELETE FROM bot_site WHERE bot_id = $1 AND NOT allowed", desk.bot["id"])
            await audit(conn, desk, f"Changed {desk.bot['name']}", ", ".join(_CHANGED[k] for k in sent))
        row = await conn.fetchrow("SELECT * FROM bot WHERE id = $1", desk.bot["id"])
    return bot_view(row)


@router.delete("/{bid}")
async def remove(app: App, desk: AdminDesk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        await conn.execute("DELETE FROM bot WHERE id = $1", desk.bot["id"])
        await audit(conn, desk, "Deleted a bot", desk.bot["name"])
    return {"ok": True}


# --- On the website ------------------------------------------------------------------------------


class SiteToCheck(Body):
    url: str = Field(min_length=3, max_length=2000)


@router.post("/{bid}/check")
async def check_install(body: SiteToCheck, app: App, desk: ViewDesk) -> dict[str, Any]:
    """Open the page like a visitor would and look for the embed code."""
    app.limiter.hit(f"check:{desk.id}", capacity=10, per_seconds=60)
    url = body.url if "://" in body.url else f"https://{body.url}"
    page = await app.fetcher.fetch(url, max_bytes=3_000_000, timeout=12)
    if page.status >= 400:
        raise Invalid(f"The website answered with {page.status}.", "URL_FAILED")
    html = page.body.decode("utf-8", "replace")
    scripts = re.findall(r"<script\b[^>]*widget\.js[^>]*>", html, re.I)
    keys = [k for s in scripts for k in re.findall(r"data-bot\s*=\s*[\"']?(pk_[\w-]+)", s)]
    policy = page.headers.get("content-security-policy", "")
    if desk.bot["public_key"] in keys:
        result = "found"
    elif keys:
        result = "other_bot"
    else:
        result = "incomplete" if scripts else "missing"
    allowed = origin_allowed(desk.bot, page.url, app.settings)
    return {"result": result, "url": page.url, "allowed": allowed, "policy": bool(policy) and "script-src" in policy}


# --- Numbers -------------------------------------------------------------------------------------


@router.get("/{bid}/home")
async def home(app: App, desk: ViewDesk) -> dict[str, Any]:
    week = await reports.report(app.db, desk.id, desk.bot["id"], 7)
    return await reports.home(app.db, desk.id, desk.bot["id"]) | {
        "week": {k: week[k] for k in ("now", "before", "days")}
    }


@router.get("/{bid}/report")
async def report(app: App, desk: ViewDesk, days: int = Query(default=30, ge=1, le=365)) -> dict[str, Any]:
    return await reports.report(app.db, desk.id, desk.bot["id"], days)


@router.get("/{bid}/find")
async def find(app: App, desk: ViewDesk, q: str = Query(min_length=1, max_length=100)) -> list[dict[str, Any]]:
    """For the command palette: sources, conversations and gaps whose words contain the text."""
    like = "%" + q.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
    rows = await app.db.fetch(
        """(SELECT 'source' AS type, no, NULL::uuid AS id, title AS text, kind AS more FROM source WHERE bot_id = $1 AND title ILIKE $2 ORDER BY no LIMIT 6)
           UNION ALL
           (SELECT 'conversation', no, id, subject, status FROM conversation
            WHERE workspace_id = $3 AND bot_id = $1 AND channel <> 'playground' AND subject ILIKE $2 ORDER BY last_message_at DESC LIMIT 6)
           UNION ALL
           (SELECT 'gap', no, NULL, question, status FROM gap WHERE bot_id = $1 AND question ILIKE $2 ORDER BY times DESC LIMIT 6)""",
        desk.bot["id"], like, desk.id,
    )  # fmt: skip
    return [{"type": r["type"], "no": r["no"], "id": r["id"], "text": r["text"], "more": r["more"]} for r in rows]


# --- The playground ------------------------------------------------------------------------------


class Question(Body):
    question: str = Field(max_length=4000)
    conversation: UUID | None = None


@router.post("/{bid}/ask")
async def ask(body: Question, app: App, desk: ViewDesk) -> StreamingResponse:
    """The same path as in the chat of a visitor, but nothing counts as a gap."""
    app.limiter.hit(f"playground:{desk.me.id}", capacity=20, per_seconds=60)
    question = chat.tidy_question(body.question)
    if not app.models.ready:
        raise AppError("MODELS_LOADING", "Sanad is still starting. Please try again in a minute.", 503)
    async with app.db.transaction() as conn:
        talk = None
        if body.conversation is not None:
            talk = await conn.fetchrow(
                "SELECT * FROM conversation WHERE id = $1 AND bot_id = $2 AND channel = 'playground'",
                body.conversation,
                desk.bot["id"],
            )
            if talk is None:
                raise NotFound("This conversation")
        if talk is None:
            talk = await chat.open_conversation(
                conn, desk.bot, channel="playground", subject=question, visitor_hash=str(desk.me.id)
            )
    return stream_answer(app, chat.ask(app, desk.bot, talk, question), sse("conversation", {"id": talk["id"]}))
