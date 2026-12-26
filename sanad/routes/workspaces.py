"""Everything in Setup that belongs to the whole workspace."""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Any, Literal
from uuid import UUID

from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from pydantic import Field

from sanad import plans, webhooks
from sanad.chat import tidy_email
from sanad.core.db import Row
from sanad.core.errors import AppError, Forbidden, Invalid, NotFound
from sanad.core.fetch import parse_target
from sanad.core.security import new_token, token_hash
from sanad.routes.deps import ROLES, Admin, App, Body, Me, Owner, Viewer, audit, stream_live
from sanad.workspaces import make_workspace

router = APIRouter(tags=["workspace"])

Role = Literal["admin", "agent", "viewer"]


class NewWorkspace(Body):
    name: str = Field(min_length=1, max_length=120)
    utc_offset_min: int = Field(default=330, ge=-720, le=840)


@router.post("/ws", status_code=201)
async def create(body: NewWorkspace, app: App, me: Me) -> dict[str, Any]:
    own = await app.db.fetchval("SELECT count(*) FROM member WHERE account_id = $1 AND role = 'owner'", me.id)
    if own >= 5:
        raise AppError("LIMIT_REACHED", "One account can own up to 5 workspaces.", 402)
    async with app.db.transaction() as conn:
        row = await make_workspace(conn, body.name, me.id, utc_offset_min=body.utc_offset_min)
    return {"workspace": row["id"]}


@router.get("/ws/{wid}")
async def details(app: App, place: Viewer) -> dict[str, Any]:
    w = place.workspace
    bots = await app.db.fetch(
        """SELECT b.*, (SELECT count(*) FROM source s WHERE s.bot_id = b.id AND s.version > 0) AS sources,
                  (SELECT count(*) FROM conversation c WHERE c.bot_id = b.id AND c.status = 'waiting') AS waiting,
                  (SELECT count(*) FROM conversation c WHERE c.bot_id = b.id AND c.unread AND c.channel <> 'playground') AS unread,
                  (SELECT count(*) FROM gap g WHERE g.bot_id = b.id AND g.status = 'open') AS gaps,
                  (SELECT count(*) FROM conflict f WHERE f.bot_id = b.id AND f.status = 'open') AS conflicts
           FROM bot b WHERE b.workspace_id = $1 ORDER BY b.created_at, b.id""",
        place.id,
    )
    return {
        "id": w["id"], "name": w["name"], "kind": w["kind"], "role": place.role, "utcOffsetMin": w["utc_offset_min"],
        "retentionDays": w["retention_days"], "createdAt": w["created_at"], "expiresAt": w["expires_at"],
        "usage": await plans.usage(app.db, place.id),
        "bots": [
            {"id": b["id"], "name": b["name"], "purpose": b["purpose"], "enabled": b["enabled"], "key": b["public_key"],
             "sources": b["sources"], "waiting": b["waiting"], "unread": b["unread"], "gaps": b["gaps"], "conflicts": b["conflicts"]}
            for b in bots
        ],
        "ai": {"on": app.claude.on, "model": app.settings.anthropic_model}, "models": app.models.ready,
    }  # fmt: skip


class Changes(Body):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    utc_offset_min: int | None = Field(default=None, ge=-720, le=840)
    retention_days: int | None = Field(default=None, ge=1, le=3650)


@router.patch("/ws/{wid}")
async def change(body: Changes, app: App, place: Admin) -> dict[str, Any]:
    sent = body.model_dump(exclude_unset=True)
    if any(sent.get(k, 0) is None for k in ("name", "utc_offset_min")):
        raise Invalid("This cannot be empty.")
    async with app.db.transaction() as conn:
        for name, value in sent.items():
            await conn.execute(f"UPDATE workspace SET {name} = $2 WHERE id = $1", place.id, value)
        if sent:
            await audit(conn, place, "Changed the workspace", ", ".join(sent))
    return {"ok": True}


@router.delete("/ws/{wid}")
async def remove(app: App, place: Owner) -> dict[str, Any]:
    await app.db.execute("DELETE FROM workspace WHERE id = $1", place.id)
    return {"ok": True}


class PlanChange(Body):
    plan: Literal["free", "team", "business"]


@router.put("/ws/{wid}/plan")
async def change_plan(body: PlanChange, app: App, place: Owner) -> dict[str, Any]:
    used = (await plans.usage(app.db, place.id))["used"]
    plan = plans.PLANS[body.plan]
    for what in ("bots", "sources", "members"):
        if used[what] > getattr(plan, what):
            raise Invalid(
                f"You have {used[what]} {what}, and {plan.name} includes {getattr(plan, what)}. Remove some first.",
                "TOO_MANY",
            )
    async with app.db.transaction() as conn:
        await conn.execute("UPDATE workspace SET plan = $2 WHERE id = $1", place.id, body.plan)
        await audit(conn, place, "Changed the plan", plan.name)
    return await plans.usage(app.db, place.id)


@router.get("/ws/{wid}/plans")
async def all_plans(place: Viewer) -> dict[str, Any]:
    return {k: vars(p) for k, p in plans.PLANS.items()}


@router.get("/ws/{wid}/live")
async def live(app: App, place: Viewer) -> StreamingResponse:
    return stream_live(app, place.id)


@router.get("/ws/{wid}/audit")
async def read_audit(app: App, place: Admin, before: int | None = None) -> dict[str, Any]:
    rows = await app.db.fetch(
        "SELECT * FROM audit WHERE workspace_id = $1 AND ($2::bigint IS NULL OR id < $2) ORDER BY id DESC LIMIT 51",
        place.id,
        before,
    )
    items = [
        {"id": r["id"], "who": r["who"], "action": r["action"], "target": r["target"], "at": r["created_at"]}
        for r in rows[:50]
    ]
    return {"items": items, "next": items[-1]["id"] if len(rows) > 50 else None}


# --- People --------------------------------------------------------------------------------------


@router.get("/ws/{wid}/people")
async def people(app: App, place: Viewer) -> dict[str, Any]:
    members = await app.db.fetch(
        """SELECT a.id, a.name, a.email, m.role, m.created_at, (SELECT max(last_seen_at) FROM session s WHERE s.account_id = a.id) AS seen
           FROM member m JOIN account a ON a.id = m.account_id WHERE m.workspace_id = $1 ORDER BY m.created_at, a.name""",
        place.id,
    )
    invites = await app.db.fetch(
        "SELECT * FROM invite WHERE workspace_id = $1 AND accepted_at IS NULL AND expires_at > now() ORDER BY created_at",
        place.id,
    )
    return {
        "members": [
            {
                "id": m["id"],
                "name": m["name"],
                "email": m["email"],
                "role": m["role"],
                "since": m["created_at"],
                "seenAt": m["seen"],
            }
            for m in members
        ],
        "invites": [
            {"id": i["id"], "email": i["email"], "role": i["role"], "expiresAt": i["expires_at"]} for i in invites
        ],
    }


class NewInvite(Body):
    email: str = Field(max_length=254)
    role: Role = "agent"


@router.post("/ws/{wid}/invites", status_code=201)
async def invite(body: NewInvite, app: App, place: Admin) -> dict[str, Any]:
    """No mail server is connected: the link comes back once, and the admin sends it themselves."""
    address = tidy_email(body.email)
    if not address:
        raise Invalid("Please enter an email address.")
    async with app.db.transaction() as conn:
        await plans.require(conn, place.id, "members")
        there = await conn.fetchval(
            "SELECT 1 FROM member m JOIN account a ON a.id = m.account_id WHERE m.workspace_id = $1 AND lower(a.email) = lower($2)",
            place.id,
            address,
        )
        if there:
            raise Invalid("This person is already in the workspace.", "ALREADY_THERE")
        await conn.execute("DELETE FROM invite WHERE workspace_id = $1 AND lower(email) = lower($2)", place.id, address)
        token = new_token()
        await conn.execute(
            "INSERT INTO invite (workspace_id, token_hash, email, role, invited_by, expires_at) VALUES ($1, $2, $3, $4, $5, $6)",
            place.id, token_hash(token), address, body.role, place.me.id, datetime.now(UTC) + timedelta(days=7),
        )  # fmt: skip
        await audit(conn, place, "Invited", f"{address} as {body.role}")
    return {"link": f"{app.settings.web_url}/join/{token}"}


@router.delete("/ws/{wid}/invites/{iid}")
async def withdraw(iid: UUID, app: App, place: Admin) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        email = await conn.fetchval(
            "DELETE FROM invite WHERE id = $1 AND workspace_id = $2 RETURNING email", iid, place.id
        )
        if email is None:
            raise NotFound("This invitation")
        await audit(conn, place, "Withdrew an invitation", email)
    return {"ok": True}


class NewRole(Body):
    role: Literal["owner", "admin", "agent", "viewer"]


async def _member(conn: Any, place: Admin, aid: UUID) -> Row:
    """The row of another member that this person may change."""
    row: Row | None = await conn.fetchrow(
        "SELECT m.role, a.name FROM member m JOIN account a ON a.id = m.account_id WHERE m.workspace_id = $1 AND a.id = $2 FOR UPDATE OF m",
        place.id, aid,
    )  # fmt: skip
    if row is None:
        raise NotFound("This person")
    if ROLES.index(row["role"]) > ROLES.index(place.role):
        raise Forbidden("Only an owner can change an owner.")
    if row["role"] == "owner":
        owners = await conn.fetch(
            "SELECT 1 FROM member WHERE workspace_id = $1 AND role = 'owner' FOR UPDATE", place.id
        )
        if len(owners) == 1:
            raise Invalid("A workspace needs an owner. Make somebody else the owner first.", "LAST_OWNER")
    return row


@router.patch("/ws/{wid}/people/{aid}")
async def change_role(aid: UUID, body: NewRole, app: App, place: Admin) -> dict[str, Any]:
    if ROLES.index(body.role) > ROLES.index(place.role):
        raise Forbidden("You cannot give more rights than you have.")
    async with app.db.transaction() as conn:
        row = await _member(conn, place, aid)
        await conn.execute(
            "UPDATE member SET role = $3 WHERE workspace_id = $1 AND account_id = $2", place.id, aid, body.role
        )
        await audit(conn, place, "Changed a role", f"{row['name']}: {row['role']} to {body.role}")
    return {"ok": True}


@router.delete("/ws/{wid}/people/{aid}")
async def remove_member(aid: UUID, app: App, place: Viewer) -> dict[str, Any]:
    if aid != place.me.id and not place.may("admin"):
        raise Forbidden
    async with app.db.transaction() as conn:
        row = await _member(conn, place, aid)
        await conn.execute("DELETE FROM member WHERE workspace_id = $1 AND account_id = $2", place.id, aid)
        await audit(
            conn, place, "Removed from the workspace" if aid != place.me.id else "Left the workspace", row["name"]
        )
    return {"ok": True}


# --- API keys ------------------------------------------------------------------------------------


@router.get("/ws/{wid}/keys")
async def keys(app: App, place: Admin) -> list[dict[str, Any]]:
    rows = await app.db.fetch(
        """SELECT k.*, a.name AS by FROM api_key k LEFT JOIN account a ON a.id = k.created_by
           WHERE k.workspace_id = $1 AND k.revoked_at IS NULL ORDER BY k.created_at DESC""",
        place.id,
    )
    return [
        {
            "id": r["id"],
            "name": r["name"],
            "hint": r["hint"],
            "by": r["by"],
            "createdAt": r["created_at"],
            "lastUsedAt": r["last_used_at"],
        }
        for r in rows
    ]


class NewKey(Body):
    name: str = Field(min_length=1, max_length=80)


@router.post("/ws/{wid}/keys", status_code=201)
async def make_key(body: NewKey, app: App, place: Admin) -> dict[str, Any]:
    token = new_token("sanad_sk_")
    async with app.db.transaction() as conn:
        await conn.execute(
            "INSERT INTO api_key (workspace_id, name, hint, token_hash, created_by) VALUES ($1, $2, $3, $4, $5)",
            place.id, body.name, f"{token[:13]}…{token[-4:]}", token_hash(token), place.me.id,
        )  # fmt: skip
        await audit(conn, place, "Created an API key", body.name)
    return {"key": token}


@router.delete("/ws/{wid}/keys/{kid}")
async def revoke_key(kid: UUID, app: App, place: Admin) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        name = await conn.fetchval(
            "UPDATE api_key SET revoked_at = now() WHERE id = $1 AND workspace_id = $2 AND revoked_at IS NULL RETURNING name",
            kid,
            place.id,
        )
        if name is None:
            raise NotFound("This key")
        await audit(conn, place, "Revoked an API key", name)
    return {"ok": True}


# --- Webhooks ------------------------------------------------------------------------------------


@router.get("/ws/{wid}/webhooks")
async def hooks(app: App, place: Admin) -> list[dict[str, Any]]:
    rows = await app.db.fetch(
        """SELECT w.*, d.created_at AS last_at, d.status AS last_status, d.error AS last_error FROM webhook w
             LEFT JOIN LATERAL (SELECT * FROM webhook_delivery d WHERE d.webhook_id = w.id AND d.attempts > 0
                                ORDER BY d.created_at DESC LIMIT 1) d ON true
           WHERE w.workspace_id = $1 ORDER BY w.created_at""",
        place.id,
    )
    return [
        {"id": r["id"], "url": r["url"], "secret": r["secret"], "events": r["events"], "active": r["active"], "createdAt": r["created_at"],
         "last": None if r["last_at"] is None else {"at": r["last_at"], "status": r["last_status"], "error": r["last_error"]}}
        for r in rows
    ]  # fmt: skip


Events = Field(min_length=1, max_length=len(webhooks.EVENTS))
EventName = Literal["conversation.waiting", "gap.opened", "source.failed", "exam.finished"]


class NewHook(Body):
    url: str = Field(max_length=2000)
    events: list[EventName] = Events


@router.post("/ws/{wid}/webhooks", status_code=201)
async def add_hook(body: NewHook, app: App, place: Admin) -> dict[str, Any]:
    target = parse_target(body.url, private=app.settings.private_urls)
    if await app.db.fetchval("SELECT count(*) FROM webhook WHERE workspace_id = $1", place.id) >= 10:
        raise Invalid("A workspace can have up to 10 webhooks.")
    async with app.db.transaction() as conn:
        hook = await conn.fetchval(
            "INSERT INTO webhook (workspace_id, url, secret, events) VALUES ($1, $2, $3, $4) RETURNING id",
            place.id, target.url, "whsec_" + secrets.token_urlsafe(24), sorted(set(body.events)),
        )  # fmt: skip
        await audit(conn, place, "Added a webhook", target.host)
    return {"id": hook}


class HookChanges(Body):
    active: bool | None = None
    events: list[EventName] | None = Field(default=None, min_length=1)


@router.patch("/ws/{wid}/webhooks/{hid}")
async def change_hook(hid: UUID, body: HookChanges, app: App, place: Admin) -> dict[str, Any]:
    done = await app.db.fetchval(
        """UPDATE webhook SET active = coalesce($3, active), events = coalesce($4, events) WHERE id = $1 AND workspace_id = $2 RETURNING id""",
        hid, place.id, body.active, body.events,
    )  # fmt: skip
    if done is None:
        raise NotFound("This webhook")
    return {"ok": True}


@router.delete("/ws/{wid}/webhooks/{hid}")
async def remove_hook(hid: UUID, app: App, place: Admin) -> dict[str, Any]:
    async with app.db.transaction() as conn:
        url = await conn.fetchval(
            "DELETE FROM webhook WHERE id = $1 AND workspace_id = $2 RETURNING url", hid, place.id
        )
        if url is None:
            raise NotFound("This webhook")
        await audit(conn, place, "Removed a webhook", url)
    return {"ok": True}


@router.post("/ws/{wid}/webhooks/{hid}/test")
async def test_hook(hid: UUID, app: App, place: Admin) -> dict[str, Any]:
    app.limiter.hit(f"hook-test:{place.id}", capacity=10, per_seconds=60)
    async with app.db.transaction() as conn:
        if (
            await conn.fetchval("SELECT active FROM webhook WHERE id = $1 AND workspace_id = $2", hid, place.id)
            is not True
        ):
            raise Invalid("Switch the webhook on first.")
        delivery = await webhooks.send(conn, place.id, hid, "ping", {"message": "Sanad can reach you."})
    app.jobs.wake()
    return {"delivery": delivery}


@router.get("/ws/{wid}/webhooks/{hid}/deliveries")
async def deliveries(hid: UUID, app: App, place: Admin) -> list[dict[str, Any]]:
    rows = await app.db.fetch(
        "SELECT * FROM webhook_delivery WHERE webhook_id = $1 AND workspace_id = $2 ORDER BY created_at DESC LIMIT 30",
        hid,
        place.id,
    )
    return [
        {"id": r["id"], "event": r["event"], "payload": r["payload"], "attempts": r["attempts"], "status": r["status"], "error": r["error"],
         "ms": r["ms"], "at": r["created_at"], "deliveredAt": r["delivered_at"]} for r in rows
    ]  # fmt: skip
