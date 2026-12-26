"""The chat on somebody else's website.

There are no cookies and no accounts here. A visitor gets a random token with the first question and sends
it as a header; it opens the conversations of that visitor and nothing else. A source can only be opened
through a citation in one of these conversations, so nobody can walk through the documents by counting.

The website's address (`Origin`) is checked against the list of the bot. That keeps other websites from
using it. It is no wall against somebody who writes their own program: the rate limits and the plan are.
"""

from typing import Annotated, Any, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import Field

from sanad import chat, knowledge
from sanad.core.db import Row
from sanad.core.errors import AppError, Forbidden, NotFound
from sanad.core.events import publish, sse
from sanad.core.ratelimit import client_ip
from sanad.core.security import new_token, token_hash
from sanad.routes.deps import App, Body, origin_allowed, stream_answer, stream_live, tidy_site
from sanad.routes.sources import picture_of

router = APIRouter(prefix="/w/{key}", tags=["widget"])


async def bot_for(key: str, request: Request, app: App) -> Row:
    row = await app.db.fetchrow(
        """SELECT b.*, w.kind AS workspace_kind, w.utc_offset_min FROM bot b JOIN workspace w ON w.id = b.workspace_id
           WHERE b.public_key = $1 AND b.purpose = 'public' AND (w.expires_at IS NULL OR w.expires_at > now())""",
        key,
    )
    if row is None:
        raise NotFound("This chat")
    if not row["enabled"]:
        raise AppError("SWITCHED_OFF", "This chat is switched off.", 403)
    origin = request.headers.get("origin", "")
    if origin and not origin_allowed(row, origin, app.settings):
        raise Forbidden(f"This chat is not allowed on {tidy_site(origin)}. Its owner can add the website in Sanad.")
    return row


WidgetBot = Annotated[Row, Depends(bot_for)]
Token = Annotated[str, Header(alias="X-Sanad-Visitor", max_length=200)]


@router.get("/config")
async def config(key: str, request: Request, app: App) -> dict[str, Any]:
    origin = request.headers.get("origin", "")
    try:
        bot = await bot_for(key, request, app)
    except Forbidden:
        await _seen(app, key, origin, allowed=False)
        raise
    await _seen(app, key, origin, allowed=True)
    contact = bot["contact"]
    return {
        "name": bot["name"], "company": chat.company_of(bot), "greeting": bot["greeting"], "suggestions": bot["suggestions"], "look": bot["look"],
        "person": bool(contact.get("person", True)), "personHere": bool(contact.get("person", True)) and await chat.somebody_there(app, bot),
        "ready": app.models.ready,
    }  # fmt: skip


async def _seen(app: App, key: str, origin: str, *, allowed: bool) -> None:
    """Shows the owner where the chat runs, and where somebody tried."""
    if not origin or origin == "null" or len(origin) > 200:
        return
    await app.db.execute(
        """INSERT INTO bot_site (bot_id, origin, allowed)
           SELECT id, $2, $3 FROM bot b WHERE public_key = $1 AND (SELECT count(*) FROM bot_site WHERE bot_id = b.id) < 200
           ON CONFLICT (bot_id, origin) DO UPDATE SET opens = bot_site.opens + 1, last_seen_at = now(), allowed = $3""",
        key, origin.rstrip("/"), allowed,
    )  # fmt: skip


# --- Asking --------------------------------------------------------------------------------------


class Ask(Body):
    question: str = Field(max_length=4000)
    conversation: UUID | None = None
    page: str = Field(default="", max_length=2000)


@router.post("/ask")
async def ask(body: Ask, request: Request, app: App, bot: WidgetBot, visitor: Token = "") -> StreamingResponse:
    question = chat.tidy_question(body.question)
    app.limiter.hit(f"w:{bot['id']}:{client_ip(request)}", capacity=15, per_seconds=60)
    app.limiter.hit(f"w:{bot['id']}", capacity=240, per_seconds=60)
    if not app.models.ready:
        raise AppError("MODELS_LOADING", "Sanad is still starting. Please try again in a minute.", 503)
    fresh = ""
    if len(visitor) < 32:
        visitor = fresh = new_token("v_")
    talk = None
    if body.conversation is not None and not fresh:
        talk = await _talk(app, bot, body.conversation, visitor)
    if talk is None:
        async with app.db.transaction() as conn:
            talk = await chat.open_conversation(
                conn,
                bot,
                visitor_hash=token_hash(visitor),
                origin=request.headers.get("origin", ""),
                page_url=body.page.split("#")[0],
                subject=question,
            )
            await publish(conn, bot["workspace_id"], "conversation", id=talk["id"])
    first = {"id": talk["id"], "no": talk["no"]} | ({"visitor": fresh} if fresh else {})
    return stream_answer(app, chat.ask(app, bot, talk, question), sse("conversation", first))


async def _talk(app: App, bot: Row, cid: UUID, visitor: str) -> Row | None:
    return await app.db.fetchrow(
        "SELECT * FROM conversation WHERE id = $1 AND bot_id = $2 AND visitor_hash = $3 AND channel = 'widget'",
        cid,
        bot["id"],
        token_hash(visitor),
    )


async def talk_for(cid: UUID, app: App, bot: WidgetBot, visitor: Token = "") -> Row:
    row = await _talk(app, bot, cid, visitor) if visitor else None
    if row is None:
        raise NotFound("This conversation")
    return row


Talk = Annotated[Row, Depends(talk_for)]


@router.get("/conversations/{cid}")
async def restore(app: App, talk: Talk) -> dict[str, Any]:
    rows = await app.db.fetch(
        "SELECT * FROM message WHERE conversation_id = $1 AND role <> 'note' ORDER BY seq", talk["id"]
    )
    person = await app.db.fetchval("SELECT name FROM account WHERE id = $1", talk["assigned_to"])
    return {
        "id": talk["id"], "status": talk["status"], "person": person if talk["status"] == "person" else None,
        "messages": [chat.message_view(r, inside=False) for r in rows],
    }  # fmt: skip


@router.get("/conversations/{cid}/live")
async def live(app: App, talk: Talk) -> StreamingResponse:
    async def turn(event: dict[str, Any]) -> dict[str, Any] | None:
        if event["type"] == "message":
            row = await app.db.fetchrow(
                "SELECT * FROM message WHERE id = $1 AND role <> 'note'", UUID(event["message"])
            )
            return None if row is None else {"type": "message", "message": chat.message_view(row, inside=False)}
        return event

    return stream_live(app, talk["id"], turn)


class Person(Body):
    name: str = Field(default="", max_length=120)
    email: str = Field(default="", max_length=254)


@router.post("/conversations/{cid}/person")
async def call_person(body: Person, app: App, bot: WidgetBot, talk: Talk) -> dict[str, Any]:
    """Ask for a person, or leave an address when nobody is there."""
    app.limiter.hit(f"person:{talk['id']}", capacity=5, per_seconds=300)
    if not bot["contact"].get("person", True):
        raise Forbidden("Nobody answers here in person.")
    email = chat.tidy_email(body.email)
    async with app.db.transaction() as conn:
        message = await chat.call_person(conn, app, bot, talk["id"], talk["language"], name=body.name, email=email)
    return chat.message_view(message, inside=False)


class Rating(Body):
    rating: Literal[-1, 0, 1]
    note: str = Field(default="", max_length=500)


@router.post("/conversations/{cid}/messages/{mid}/rate")
async def rate(mid: UUID, body: Rating, app: App, talk: Talk) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        done = await conn.fetchval(
            "UPDATE message SET rating = nullif($3::int, 0), rating_note = $4 WHERE id = $1 AND conversation_id = $2 AND role = 'bot' RETURNING id",
            mid, talk["id"], body.rating, body.note,
        )  # fmt: skip
        if done is None:
            raise NotFound("This message")
        # The worst one speaks for the conversation: that is the one to look at.
        await conn.execute(
            "UPDATE conversation SET rating = (SELECT min(rating) FROM message WHERE conversation_id = $1) WHERE id = $1",
            talk["id"],
        )
        await publish(conn, talk["workspace_id"], "conversation", id=talk["id"])
    return {"ok": True}


# --- Where it is written -------------------------------------------------------------------------


async def _cited(app: App, talk: Row, mid: UUID, index: int) -> tuple[Row, dict[str, Any]]:
    citations = await app.db.fetchval(
        "SELECT citations FROM message WHERE id = $1 AND conversation_id = $2", mid, talk["id"]
    )
    if not citations or not 0 <= index < len(citations):
        raise NotFound("This source")
    citation: dict[str, Any] = citations[index]
    source = await app.db.fetchrow(
        "SELECT * FROM source WHERE bot_id = $1 AND no = $2", talk["bot_id"], citation["src"]
    )
    if source is None:
        raise AppError("SOURCE_GONE", "This source has been removed in the meantime.", 404)
    if not source["open_to_visitors"] or not citation["open"]:
        raise Forbidden("This source is not open to visitors.")
    return source, citation


@router.get("/conversations/{cid}/messages/{mid}/sources/{index}")
async def cited_page(mid: UUID, index: int, app: App, talk: Talk) -> dict[str, Any]:
    source, citation = await _cited(app, talk, mid, index)
    word = citation.get("w")
    page = await knowledge.page_view(
        app.db, source, citation["page"], citation["s"], words=tuple(word) if word else None
    )
    return page | {"title": page["title"] if source["kind"] in ("site", "qa") else source["title"], "kind": source["kind"], "pages": source["pages"],
                   "sentences": citation["s"], "exact": word}  # fmt: skip


@router.get("/conversations/{cid}/messages/{mid}/sources/{index}/picture")
async def cited_picture(mid: UUID, index: int, app: App, talk: Talk) -> Response:
    source, citation = await _cited(app, talk, mid, index)
    return await picture_of(app, source["id"], citation["page"])
