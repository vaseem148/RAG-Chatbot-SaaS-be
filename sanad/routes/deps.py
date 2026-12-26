"""Who is asking, and what they may do.

A workspace that somebody does not belong to looks exactly like one that does not exist.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any
from urllib.parse import urlsplit
from uuid import UUID

import structlog
from fastapi import Depends, Request, Response
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict
from pydantic.alias_generators import to_camel

from sanad.chat import Saved
from sanad.core.config import Settings
from sanad.core.db import Conn, Row
from sanad.core.errors import AppError, Forbidden, NotFound, Unauthorized, error_body
from sanad.core.events import KEEP_ALIVE_SECONDS, SSE_HEADERS, sse
from sanad.core.security import new_token, token_hash
from sanad.engine.answer import Part, Step
from sanad.services import Services

log = structlog.get_logger("routes")

COOKIE = "sanad_session"
ROLES = ("viewer", "agent", "admin", "owner")


class Body(BaseModel):
    """Requests are written in camelCase, and a field nobody knows is a mistake worth telling."""

    model_config = ConfigDict(
        alias_generator=to_camel, populate_by_name=True, extra="forbid", str_strip_whitespace=True
    )


def services(request: Request) -> Services:
    app: Services = request.app.state.services
    return app


App = Annotated[Services, Depends(services)]


# --- Accounts ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Account:
    id: UUID
    name: str
    email: str
    session: str


async def maybe_account(request: Request, app: App) -> Account | None:
    token = request.cookies.get(COOKIE, "")
    if not token:
        return None
    hashed = token_hash(token)
    row = await app.db.fetchrow(
        """SELECT a.id, a.name, a.email, s.last_seen_at FROM session s JOIN account a ON a.id = s.account_id
           WHERE s.token_hash = $1 AND s.expires_at > now()""",
        hashed,
    )
    if row is None:
        return None
    if datetime.now(UTC) - row["last_seen_at"] > timedelta(minutes=10):
        await app.db.execute("UPDATE session SET last_seen_at = now() WHERE token_hash = $1", hashed)
    return Account(row["id"], row["name"], row["email"], hashed)


async def account(found: Annotated[Account | None, Depends(maybe_account)]) -> Account:
    if found is None:
        raise Unauthorized
    return found


Guest = Annotated[Account | None, Depends(maybe_account)]
Me = Annotated[Account, Depends(account)]


async def sign_in(conn: Conn, response: Response, request: Request, settings: Settings, account_id: UUID) -> None:
    token = new_token()
    lifetime = timedelta(days=settings.session_days)
    await conn.execute(
        "INSERT INTO session (token_hash, account_id, user_agent, expires_at) VALUES ($1, $2, $3, $4)",
        token_hash(token), account_id, request.headers.get("user-agent", "")[:300], datetime.now(UTC) + lifetime,
    )  # fmt: skip
    response.set_cookie(
        COOKIE,
        token,
        max_age=int(lifetime.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        path="/",
    )


def check_origin(request: Request, settings: Settings) -> None:
    """A browser names the page that sends a form. Only our own pages may change something with the cookie."""
    origin = request.headers.get("origin")
    if origin and origin.rstrip("/") not in settings.allowed_origins:
        raise Forbidden("This request came from another website.")


# --- Workspaces and bots -------------------------------------------------------------------------


@dataclass(frozen=True)
class Place:
    """An account inside a workspace."""

    me: Account
    workspace: Row
    role: str

    @property
    def id(self) -> UUID:
        found: UUID = self.workspace["id"]
        return found

    def may(self, role: str) -> bool:
        return ROLES.index(self.role) >= ROLES.index(role)


@dataclass(frozen=True)
class Desk(Place):
    """An account in front of one bot."""

    bot: Row


_NEEDS = {"agent": "answer customers", "admin": "change this", "owner": "do this"}


async def _enter(app: Services, me: Account, wid: UUID, role: str) -> Place:
    row = await app.db.fetchrow(
        """SELECT w.*, m.role FROM workspace w JOIN member m ON m.workspace_id = w.id
           WHERE w.id = $1 AND m.account_id = $2 AND w.kind <> 'template' AND (w.expires_at IS NULL OR w.expires_at > now())""",
        wid, me.id,
    )  # fmt: skip
    if row is None:
        raise NotFound("This workspace")
    place = Place(me, row, row["role"])
    if not place.may(role):
        raise Forbidden(f"You need to be {'an' if role[0] in 'ao' else 'a'} {role} to {_NEEDS[role]}.")
    return place


def _place(role: str) -> Callable[..., Awaitable[Place]]:
    async def enter(wid: UUID, app: App, me: Me) -> Place:
        return await _enter(app, me, wid, role)

    return enter


def _desk(role: str) -> Callable[..., Awaitable[Desk]]:
    async def enter(wid: UUID, bid: UUID, app: App, me: Me) -> Desk:
        place = await _enter(app, me, wid, role)
        bot = await app.db.fetchrow("SELECT * FROM bot WHERE id = $1 AND workspace_id = $2", bid, wid)
        if bot is None:
            raise NotFound("This bot")
        return Desk(place.me, place.workspace, place.role, bot)

    return enter


Viewer = Annotated[Place, Depends(_place("viewer"))]
Admin = Annotated[Place, Depends(_place("admin"))]
Owner = Annotated[Place, Depends(_place("owner"))]
ViewDesk = Annotated[Desk, Depends(_desk("viewer"))]
AgentDesk = Annotated[Desk, Depends(_desk("agent"))]
AdminDesk = Annotated[Desk, Depends(_desk("admin"))]


async def audit(conn: Conn, place: Place, action: str, target: str = "") -> None:
    await conn.execute(
        "INSERT INTO audit (workspace_id, account_id, who, action, target) VALUES ($1, $2, $3, $4, $5)",
        place.id, place.me.id, place.me.name, action, target[:300],
    )  # fmt: skip


# --- Websites ------------------------------------------------------------------------------------


def tidy_site(value: str) -> str:
    """`https://www.shop.example/help` -> `www.shop.example`. `*.shop.example` stays as it is."""
    value = value.strip().lower()
    host = urlsplit(value if "://" in value else f"https://{value}")
    try:
        port = f":{host.port}" if host.port else ""
    except ValueError:
        port = ""
    return f"{host.hostname or ''}{port}"


def origin_allowed(bot: Any, origin: str, settings: Settings) -> bool:
    """No list means every website. Our own pages show the preview, so they are always allowed."""
    if not bot["allowed_sites"] or origin.rstrip("/") in settings.allowed_origins:
        return True
    host = tidy_site(origin)
    bare = host.partition(":")[0]
    for site in bot["allowed_sites"]:
        if site.startswith("*."):
            if bare == site[2:] or bare.endswith(site[1:]):
                return True
        elif site in (host, bare):
            return True
    return False


# --- Streams -------------------------------------------------------------------------------------


def stream_answer(app: Services, events: AsyncIterator[Any], *first: bytes) -> StreamingResponse:
    """Send an answer while it is made. It is finished and stored even when the browser has left."""
    queue: asyncio.Queue[bytes | None] = asyncio.Queue()

    async def work() -> None:
        try:
            async for event in events:
                queue.put_nowait(_encode(event))
            queue.put_nowait(sse("done", {}))
        except AppError as exc:
            queue.put_nowait(sse("error", error_body(exc.code, exc.message, exc.details)["error"]))
        except Exception:
            log.exception("stream_failed")
            queue.put_nowait(
                sse("error", error_body("INTERNAL_ERROR", "Something went wrong. Please try again.")["error"])
            )
        finally:
            queue.put_nowait(None)

    async def send() -> AsyncIterator[bytes]:
        for item in first:
            yield item
        while (made := await queue.get()) is not None:
            yield made

    app.background(work())
    return StreamingResponse(send(), media_type="text/event-stream", headers=SSE_HEADERS)


def _encode(event: Any) -> bytes:
    if isinstance(event, Step):
        return sse("step", {"name": event.name, **event.detail})
    if isinstance(event, Part):
        return sse("part", {"part": event.part, "citations": event.citations})
    assert isinstance(event, Saved)
    return sse("message", event.row)


LIVE_MINUTES = 15  # then the browser comes back, and its rights are checked again


def stream_live(
    app: Services, topic: UUID, turn: Callable[[dict[str, Any]], Awaitable[dict[str, Any] | None]] | None = None
) -> StreamingResponse:
    """Pass on the events of a workspace or a conversation. `turn` changes an event or drops it."""

    async def send() -> AsyncIterator[bytes]:
        async with app.hub.subscribe(topic) as queue:
            yield b"retry: 2000\n\n" + sse("ready", {})
            loop = asyncio.get_running_loop()
            end = loop.time() + LIVE_MINUTES * 60
            while loop.time() < end:
                try:
                    event = await asyncio.wait_for(queue.get(), KEEP_ALIVE_SECONDS)
                except TimeoutError:
                    yield b": still here\n\n"
                    continue
                if event["type"] == "bye":
                    return
                if turn is not None and event["type"] != "resync":
                    changed = await turn(event)
                    if changed is None:
                        continue
                    event = changed
                yield sse("event", event)

    return StreamingResponse(send(), media_type="text/event-stream", headers=SSE_HEADERS)
