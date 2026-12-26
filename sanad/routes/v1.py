"""The public API: ask a question or add knowledge from another program.

    curl https://.../api/v1/ask -H "Authorization: Bearer sanad_sk_..." \
         -H "Content-Type: application/json" -d '{"question": "How long does a refund take?"}'
"""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Request, UploadFile
from pydantic import Field

from sanad import chat, knowledge
from sanad.core.db import Row
from sanad.core.errors import AppError, NotFound, Unauthorized
from sanad.core.security import token_hash
from sanad.routes.deps import App, Body
from sanad.routes.sources import source_view

router = APIRouter(prefix="/v1", tags=["public API"])


async def key_for(request: Request, app: App, authorization: Annotated[str, Header()] = "") -> UUID:
    scheme, _, token = authorization.partition(" ")
    row = None
    if scheme.lower() == "bearer" and token:
        row = await app.db.fetchrow(
            """UPDATE api_key k SET last_used_at = now() FROM workspace w WHERE k.token_hash = $1 AND k.revoked_at IS NULL
                 AND w.id = k.workspace_id AND (w.expires_at IS NULL OR w.expires_at > now()) RETURNING k.id, k.workspace_id""",
            token_hash(token.strip()),
        )
    if row is None:
        raise Unauthorized("Send a valid key: Authorization: Bearer sanad_sk_...")
    app.limiter.hit(f"v1:{row['id']}", capacity=120, per_seconds=60)
    workspace: UUID = row["workspace_id"]
    return workspace


Workspace = Annotated[UUID, Depends(key_for)]


async def _bot(app: App, workspace: UUID, key: str) -> Row:
    """The bot with this key, or the first one of the workspace."""
    row = await app.db.fetchrow(
        "SELECT * FROM bot WHERE workspace_id = $1 AND ($2 = '' OR public_key = $2) ORDER BY created_at, id LIMIT 1",
        workspace,
        key,
    )
    if row is None:
        raise NotFound("This bot")
    return row


class Ask(Body):
    question: str = Field(max_length=4000)
    bot: str = Field(default="", max_length=80)
    conversation: UUID | None = None


@router.post("/ask")
async def ask(body: Ask, app: App, workspace: Workspace) -> dict[str, Any]:
    question = chat.tidy_question(body.question)
    bot = await _bot(app, workspace, body.bot)
    if not app.models.ready:
        raise AppError("MODELS_LOADING", "Sanad is still starting. Please try again in a minute.", 503)
    async with app.db.transaction() as conn:
        if body.conversation is None:
            talk = await chat.open_conversation(conn, bot, channel="api", subject=question)
        else:
            talk = await conn.fetchrow(
                "SELECT * FROM conversation WHERE id = $1 AND bot_id = $2 AND channel = 'api'",
                body.conversation,
                bot["id"],
            )
            if talk is None:
                raise NotFound("This conversation")
    last: dict[str, Any] = {}
    async for event in chat.ask(app, bot, talk, question):
        if isinstance(event, chat.Saved):
            last = event.row
    known = last["outcome"] in ("answered", "partly", "disagree")
    return {
        "conversation": talk["id"], "known": known, "outcome": last["outcome"], "answer": last["text"], "language": last["language"],
        "citations": [
            {"source": c["src"], "title": c["title"], "page": c["page"], "heading": c["heading"], "quote": c["quote"], "url": c.get("url")}
            for c in (last["citations"] if known else [])
        ],
    }  # fmt: skip


@router.get("/sources")
async def sources(app: App, workspace: Workspace, bot: str = "") -> list[dict[str, Any]]:
    row = await _bot(app, workspace, bot)
    return [source_view(s) for s in await app.db.fetch("SELECT * FROM source WHERE bot_id = $1 ORDER BY no", row["id"])]


@router.post("/sources", status_code=201)
async def add_source(file: UploadFile, app: App, workspace: Workspace, bot: str = "") -> dict[str, Any]:
    row = await _bot(app, workspace, bot)
    data = await file.read(app.settings.max_upload_mb * 1024 * 1024 + 1)
    source_id = await knowledge.add_file(app, row, file.filename or "file", data, None)
    source: Any = await app.db.fetchrow("SELECT * FROM source WHERE id = $1", source_id)
    return source_view(source)


@router.get("/sources/{no}")
async def one_source(no: int, app: App, workspace: Workspace) -> dict[str, Any]:
    row = await app.db.fetchrow("SELECT * FROM source WHERE workspace_id = $1 AND no = $2", workspace, no)
    if row is None:
        raise NotFound("This source")
    return source_view(row)
