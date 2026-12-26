"""Signing up, signing in, invitations and the demo."""

from typing import Any
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Request, Response
from pydantic import Field

from sanad import plans
from sanad.chat import tidy_email
from sanad.core.db import Conn, Database
from sanad.core.errors import AppError, Invalid, NotFound, Unauthorized
from sanad.core.ratelimit import client_ip
from sanad.core.security import hash_password, token_hash, verify_password
from sanad.demo import clone
from sanad.routes.deps import COOKIE, App, Body, Guest, Me, sign_in
from sanad.workspaces import make_workspace

router = APIRouter(tags=["accounts"])

# Checked when nobody has the address, so that the answer takes as long as with a wrong password.
_NOBODY = "$argon2id$v=19$m=19456,t=2,p=1$c29tZXNhbHRzb21lc2FsdA$Q9r1vJm0nq0u1m1m8m4H0Yb1r7mE0c6Xk0o3b2r9fLw"

Password = Field(min_length=10, max_length=200)
Name = Field(min_length=1, max_length=120)


class SignUp(Body):
    name: str = Name
    email: str = Field(max_length=254)
    password: str = Password
    company: str = Field(min_length=1, max_length=120)
    utc_offset_min: int = Field(default=330, ge=-720, le=840)


class SignIn(Body):
    email: str = Field(max_length=254)
    password: str = Field(max_length=200)


async def _add_account(conn: Conn, name: str, email: str, password: str, app: App) -> UUID:
    address = tidy_email(email)
    if not address:
        raise Invalid("Please enter an email address.")
    try:
        account_id: UUID = await conn.fetchval(
            "INSERT INTO account (name, email, password_hash) VALUES ($1, $2, $3) RETURNING id",
            name, address, hash_password(password, app.settings),
        )  # fmt: skip
    except asyncpg.UniqueViolationError as exc:
        raise AppError(
            "EMAIL_TAKEN", "There is already an account with this email address. Sign in instead.", 409
        ) from exc
    return account_id


async def _check(app: App, request: Request, email: str, password: str) -> UUID:
    app.limiter.hit(f"sign-in:{client_ip(request)}:{email.lower()}", capacity=8, per_seconds=300)
    app.limiter.hit(f"sign-in:{client_ip(request)}", capacity=40, per_seconds=300)
    row = await app.db.fetchrow("SELECT id, password_hash FROM account WHERE lower(email) = lower($1)", email.strip())
    fits = verify_password((row and row["password_hash"]) or _NOBODY, password, app.settings)
    if row is None or not row["password_hash"] or not fits:
        raise Unauthorized("Email or password is wrong.")
    account_id: UUID = row["id"]
    return account_id


@router.post("/auth/sign-up", status_code=201)
async def sign_up(body: SignUp, request: Request, response: Response, app: App) -> dict[str, Any]:
    app.limiter.hit(f"sign-up:{client_ip(request)}", capacity=6, per_seconds=3600)
    async with app.db.transaction() as conn:
        account_id = await _add_account(conn, body.name, body.email, body.password, app)
        workspace = await make_workspace(conn, body.company, account_id, utc_offset_min=body.utc_offset_min)
        await sign_in(conn, response, request, app.settings, account_id)
    return {"workspace": workspace["id"]}


@router.post("/auth/sign-in")
async def sign_in_(body: SignIn, request: Request, response: Response, app: App) -> dict[str, Any]:
    account_id = await _check(app, request, body.email, body.password)
    async with app.db.transaction() as conn:
        await sign_in(conn, response, request, app.settings, account_id)
    return {"ok": True}


@router.post("/auth/sign-out")
async def sign_out(response: Response, app: App, me: Guest) -> dict[str, Any]:
    if me is not None:
        await app.db.execute("DELETE FROM session WHERE token_hash = $1", me.session)
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


@router.get("/me")
async def who_am_i(app: App, me: Guest) -> dict[str, Any]:
    """Also for visitors who are not signed in: the start page asks as well."""
    out: dict[str, Any] = {
        "account": None, "workspaces": [], "demo": app.settings.demo_enabled and await clone.ready(app.db),
        "ai": {"on": app.claude.on, "model": app.settings.anthropic_model}, "models": app.models.ready,
    }  # fmt: skip
    if me is not None:
        out["account"] = {"id": me.id, "name": me.name, "email": me.email}
        out["workspaces"] = await _workspaces(app.db, me.id)
    return out


async def _workspaces(db: Database, account_id: UUID) -> list[dict[str, Any]]:
    rows = await db.fetch(
        """SELECT w.id, w.name, w.kind, w.plan, w.expires_at, m.role FROM workspace w JOIN member m ON m.workspace_id = w.id
           WHERE m.account_id = $1 AND w.kind <> 'template' AND (w.expires_at IS NULL OR w.expires_at > now()) ORDER BY m.created_at""",
        account_id,
    )
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "kind": r["kind"],
            "plan": r["plan"],
            "role": r["role"],
            "expiresAt": r["expires_at"],
        }
        for r in rows
    ]


class Profile(Body):
    name: str = Name


@router.patch("/me")
async def rename(body: Profile, app: App, me: Me) -> dict[str, Any]:
    await app.db.execute("UPDATE account SET name = $2 WHERE id = $1", me.id, body.name)
    return {"ok": True}


class NewPassword(Body):
    now: str = Field(max_length=200)
    new: str = Password


@router.post("/me/password")
async def change_password(body: NewPassword, request: Request, app: App, me: Me) -> dict[str, Any]:
    await _check(app, request, me.email, body.now)
    async with app.db.transaction() as conn:
        await conn.execute(
            "UPDATE account SET password_hash = $2 WHERE id = $1", me.id, hash_password(body.new, app.settings)
        )
        await conn.execute("DELETE FROM session WHERE account_id = $1 AND token_hash <> $2", me.id, me.session)
    return {"ok": True}


# --- The demo ------------------------------------------------------------------------------------


@router.post("/demo", status_code=201)
async def start_demo(request: Request, response: Response, app: App) -> dict[str, Any]:
    """A copy of the demo company for this visitor alone. It is deleted after a day."""
    if not app.settings.demo_enabled:
        raise NotFound("The demo")
    app.limiter.hit(f"demo:{client_ip(request)}", capacity=10, per_seconds=3600)
    async with app.db.transaction() as conn:
        workspace, account_id = await clone.for_visitor(conn, app.settings)
        await sign_in(conn, response, request, app.settings, account_id)
    return {"workspace": workspace}


# --- Invitations ---------------------------------------------------------------------------------


async def _invite(app: App, token: str) -> Any:
    row = await app.db.fetchrow(
        """SELECT i.*, w.name AS workspace, a.name AS inviter FROM invite i JOIN workspace w ON w.id = i.workspace_id
             LEFT JOIN account a ON a.id = i.invited_by
           WHERE i.token_hash = $1 AND i.accepted_at IS NULL AND i.expires_at > now()""",
        token_hash(token),
    )
    if row is None:
        raise AppError("INVITE_GONE", "This invitation has been used or has expired. Ask for a new one.", 404)
    return row


@router.get("/invites/{token}")
async def read_invite(token: str, app: App) -> dict[str, Any]:
    row = await _invite(app, token)
    known = await app.db.fetchval(
        "SELECT password_hash IS NOT NULL FROM account WHERE lower(email) = lower($1)", row["email"]
    )
    return {
        "workspace": row["workspace"],
        "role": row["role"],
        "email": row["email"],
        "inviter": row["inviter"],
        "hasAccount": bool(known),
    }


class Accept(Body):
    name: str = Field(default="", max_length=120)
    password: str = Field(default="", max_length=200)


@router.post("/invites/{token}/accept")
async def accept_invite(
    token: str, body: Accept, request: Request, response: Response, app: App, me: Guest
) -> dict[str, Any]:
    """The invitation belongs to an address: somebody else who has the link cannot use their own account."""
    row = await _invite(app, token)
    account_id = me.id if me is not None and me.email.lower() == row["email"].lower() else None
    if account_id is None and await app.db.fetchval(
        "SELECT 1 FROM account WHERE lower(email) = lower($1)", row["email"]
    ):
        account_id = await _check(app, request, row["email"], body.password)
    async with app.db.transaction() as conn:
        if account_id is None:
            if not body.name or len(body.password) < 10:
                raise Invalid("Please enter your name and a password with at least 10 characters.")
            account_id = await _add_account(conn, body.name, row["email"], body.password, app)
        taken = await conn.fetchval(
            "UPDATE invite SET accepted_at = now() WHERE id = $1 AND accepted_at IS NULL RETURNING id", row["id"]
        )
        if taken is None:
            raise AppError("INVITE_GONE", "This invitation has just been used.", 409)
        await plans.require(conn, row["workspace_id"], "members")
        await conn.execute(
            """INSERT INTO member (workspace_id, account_id, role) VALUES ($1, $2, $3)
               ON CONFLICT (workspace_id, account_id) DO NOTHING""",
            row["workspace_id"], account_id, row["role"],
        )  # fmt: skip
        await sign_in(conn, response, request, app.settings, account_id)
    return {"workspace": row["workspace_id"]}
