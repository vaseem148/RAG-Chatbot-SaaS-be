"""Every visitor of the demo gets a copy of the demo company.

The template is made once with the real engine (`sanad/demo/prepare.py`) and shipped as a file. Loading it
needs no models, and a copy is a dozen `INSERT ... SELECT` statements: a visitor waits for less than a
second. New ids are derived from the old ones, so references stay right without a list of pairs.

Times move with the calendar. What was new when the template was made is new for the visitor, and older
days move by whole days, so that the mornings stay mornings.
"""

import asyncio
import base64
import hashlib
import json
import secrets
import zipfile
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import numpy as np
import structlog

from sanad.core.config import ROOT, Settings
from sanad.core.db import Conn, Database
from sanad.core.errors import AppError

log = structlog.get_logger("demo")

FILE = ROOT / "demo" / "template.zip"
PUBLIC_KEY = "pk_kuruvi_demo"  # the bot on the public website of the demo company
RECENT = timedelta(hours=3)
WEBSITE = "https://www.kuruvi.example"  # in the file; loaded, it is /kuruvi of the web app, so links open

# In the order of their references. Left out: sessions, keys, webhooks and everything else that is secret.
TABLES = (
    "bot", "source", "source_page", "passage", "qa", "conversation", "message", "gap", "gap_question", "conflict",
    "exam_question", "exam_run", "exam_result", "audit",
)  # fmt: skip
OWN_IDS = {"id", "workspace_id", "bot_id", "source_id", "conversation_id", "gap_id", "qa_id", "run_id", "question_id"}
PEOPLE = {"assigned_to", "author_id", "added_by", "written_by", "settled_by", "started_by", "account_id"}


async def ready(db: Database) -> bool:
    return bool(await db.fetchval("SELECT EXISTS (SELECT 1 FROM workspace WHERE kind = 'template')"))


async def load(db: Database, web_url: str, file: Path = FILE) -> None:
    """Bring the template of this version into the database, and the bot of the public demo website."""
    if not file.exists():  # noqa: ASYNC240
        log.warning("no_demo_template", file=str(file))
        return
    version = hashlib.sha256(await asyncio.to_thread(file.read_bytes) + web_url.encode()).hexdigest()
    async with db.transaction() as conn:
        await conn.execute("SELECT pg_advisory_xact_lock(7262302)")
        if await conn.fetchval("SELECT value FROM setting WHERE name = 'demo'") == version:
            return
        await conn.execute(
            "DELETE FROM workspace WHERE kind = 'template' OR id IN (SELECT workspace_id FROM bot WHERE public_key = $1)",
            PUBLIC_KEY,
        )
        template = await _import(conn, file, web_url)
        public = await copy(conn, template, web_url, kind="demo", owner=None)
        await conn.execute("DELETE FROM conversation WHERE workspace_id = $1", public)
        await conn.execute("DELETE FROM gap WHERE workspace_id = $1", public)
        await conn.execute("DELETE FROM bot WHERE workspace_id = $1 AND purpose = 'internal'", public)
        await conn.execute("UPDATE bot SET public_key = $2 WHERE workspace_id = $1", public, PUBLIC_KEY)
        await conn.execute(
            "INSERT INTO setting VALUES ('demo', $1) ON CONFLICT (name) DO UPDATE SET value = $1", version
        )
    log.info("demo_loaded")


async def for_visitor(conn: Conn, settings: Settings) -> tuple[UUID, UUID]:
    """A workspace that lives for a day, and the account that owns it."""
    template = await conn.fetchval("SELECT id FROM workspace WHERE kind = 'template'")
    if template is None:
        raise AppError("NO_DEMO", "The demo is not ready yet. Please try again in a minute.", 503)
    await conn.execute("SELECT pg_advisory_xact_lock(7262303)")
    running = await conn.fetchval("SELECT count(*) FROM workspace WHERE kind = 'demo' AND expires_at > now()")
    if running >= settings.demo_limit:
        oldest = await conn.fetchval(
            """DELETE FROM workspace WHERE id = (SELECT id FROM workspace WHERE kind = 'demo' AND expires_at IS NOT NULL
                 AND created_at < now() - interval '1 hour' ORDER BY created_at LIMIT 1) RETURNING id"""
        )
        if oldest is None:
            raise AppError(
                "DEMO_FULL", "Many people are looking at the demo right now. Please try again in an hour.", 503
            )
    owner = await conn.fetchrow(
        "SELECT a.* FROM member m JOIN account a ON a.id = m.account_id WHERE m.workspace_id = $1 AND m.role = 'owner'",
        template,
    )
    first = owner["email"].partition("@")[0]
    account_id = await conn.fetchval(
        "INSERT INTO account (name, email) VALUES ($1, $2) RETURNING id",
        owner["name"],
        f"{first}+{secrets.token_hex(5)}@kuruvi.example",
    )
    workspace = await copy(
        conn, template, settings.web_url, kind="demo", owner=(owner["id"], account_id), hours=settings.demo_hours
    )
    return workspace, account_id


async def copy(
    conn: Conn, template: UUID, web_url: str, *, kind: str, owner: tuple[UUID, UUID] | None, hours: int | None = None
) -> UUID:
    new = uuid4()
    made: datetime = await conn.fetchval("SELECT created_at FROM workspace WHERE id = $1", template)
    now = datetime.now(UTC)
    exact = now - made
    days = timedelta(days=exact.days)
    await conn.execute(
        """INSERT INTO workspace (id, name, kind, plan, utc_offset_min, source_no, conversation_no, gap_no, created_at, expires_at)
           SELECT $2, name, $3, plan, utc_offset_min, source_no, conversation_no, gap_no, now(), $4 FROM workspace WHERE id = $1""",
        template, new, kind, now + timedelta(hours=hours) if hours else None,
    )  # fmt: skip
    before, after = owner or (None, None)
    await conn.execute(
        """INSERT INTO member (workspace_id, account_id, role, created_at)
           SELECT $2, CASE WHEN account_id = $3::uuid THEN $4::uuid ELSE account_id END, role, created_at FROM member WHERE workspace_id = $1""",
        template, new, before, after,
    )  # fmt: skip
    for table in TABLES:
        names, values = [], []
        for column, kind_of_value in await _columns(conn, table):
            if table == "audit" and column == "id":
                continue
            names.append(column)
            if column == "workspace_id":
                values.append("p.new")
            elif column in OWN_IDS:
                values.append(f"md5(p.new::text || t.{column}::text)::uuid")
            elif column in PEOPLE:
                values.append(f"CASE WHEN t.{column} = p.before THEN p.after ELSE t.{column} END")
            elif column == "public_key":
                values.append("'pk_' || left(md5(p.new::text || t.public_key), 20)")
            elif kind_of_value == "timestamp with time zone":
                values.append(f"t.{column} + CASE WHEN t.{column} > p.recent THEN p.exact ELSE p.days END")
            else:
                values.append(f"t.{column}")
        await conn.execute(
            f"""WITH p AS (SELECT $2::uuid AS new, $3::uuid AS before, $4::uuid AS after, $5::timestamptz AS recent,
                                  $6::interval AS exact, $7::interval AS days)
                INSERT INTO {table} ({", ".join(names)}) SELECT {", ".join(values)} FROM {table} t, p WHERE t.workspace_id = $1""",
            template, new, before, after, made - RECENT, exact, days,
        )  # fmt: skip
    await conn.execute(
        """INSERT INTO bot_site (bot_id, origin, opens, first_seen_at)
           SELECT id, $2, 3180, now() - interval '47 days' FROM bot WHERE workspace_id = $1 AND purpose = 'public'""",
        new,
        web_url,
    )
    return new


async def _columns(conn: Conn, table: str) -> list[tuple[str, str]]:
    rows = await conn.fetch(
        "SELECT column_name, data_type FROM information_schema.columns WHERE table_schema = 'public' AND table_name = $1 ORDER BY ordinal_position",
        table,
    )
    return [(r["column_name"], r["data_type"]) for r in rows]


# --- The file ------------------------------------------------------------------------------------


async def export(conn: Conn, workspace: UUID, file: Path) -> None:
    with zipfile.ZipFile(file, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as out:
        people = "SELECT a.id, a.name, a.email, a.created_at FROM account a JOIN member m ON m.account_id = a.id WHERE m.workspace_id = $1 ORDER BY a.email"
        for name, sql in (
            ("account", people), ("workspace", "SELECT * FROM workspace WHERE id = $1"),
            ("member", "SELECT * FROM member WHERE workspace_id = $1 ORDER BY created_at, account_id"),
            *((t, f"SELECT * FROM {t} WHERE workspace_id = $1 ORDER BY 1, 2") for t in TABLES),
        ):  # fmt: skip
            rows = [_plain(r) for r in await conn.fetch(sql, workspace)]
            out.writestr(_entry(f"{name}.jsonl"), "\n".join(json.dumps(r, ensure_ascii=False) for r in rows))
        blobs = await conn.fetch(
            """SELECT * FROM blob WHERE sha IN (SELECT file_sha FROM source WHERE workspace_id = $1 AND file_sha IS NOT NULL
                 UNION SELECT image_sha FROM source_page WHERE workspace_id = $1 AND image_sha IS NOT NULL) ORDER BY sha""",
            workspace,
        )
        out.writestr(
            _entry("blob.jsonl"), "\n".join(json.dumps({"sha": b["sha"], "media_type": b["media_type"]}) for b in blobs)
        )
        for b in blobs:
            out.writestr(_entry(f"blobs/{b['sha']}"), b["data"])


def _entry(name: str) -> zipfile.ZipInfo:
    """Always the same date, so that the same content gives the same file."""
    info = zipfile.ZipInfo(name, (2026, 1, 1, 0, 0, 0))
    info.compress_type = zipfile.ZIP_DEFLATED
    return info


def _plain(row: Any) -> dict[str, Any]:
    def value(v: Any) -> Any:
        if isinstance(v, np.ndarray):
            return base64.b64encode(v.astype("<f4").tobytes()).decode()
        if isinstance(v, datetime):
            return v.isoformat()
        return v if v is None or isinstance(v, (str, int, float, bool, list, dict)) else str(v)

    return {k: value(v) for k, v in row.items()}


async def _import(conn: Conn, file: Path, web_url: str) -> UUID:
    with zipfile.ZipFile(file) as z:

        def rows(name: str) -> list[dict[str, Any]]:
            text = z.read(f"{name}.jsonl").decode("utf-8").replace(WEBSITE, f"{web_url}/kuruvi")
            if name == "bot":
                text = text.replace(WEBSITE.partition("//")[2], web_url.partition("//")[2])
            return [json.loads(line) for line in text.splitlines() if line]

        for b in rows("blob"):
            data = z.read(f"blobs/{b['sha']}")
            await conn.execute(
                "INSERT INTO blob (sha, media_type, size, data) VALUES ($1, $2, $3, $4) ON CONFLICT DO NOTHING",
                b["sha"],
                b["media_type"],
                len(data),
                data,
            )
        for a in rows("account"):
            await conn.execute(
                "INSERT INTO account (id, name, email, created_at) VALUES ($1, $2, $3, $4) ON CONFLICT (id) DO UPDATE SET name = $2",
                UUID(a["id"]), a["name"], a["email"], datetime.fromisoformat(a["created_at"]),
            )  # fmt: skip
        workspace = rows("workspace")[0]
        for table in ("workspace", "member", *TABLES):
            found = rows(table)
            if not found:
                continue
            kinds = {c: t for c, t in await _types(conn, table) if not (table == "audit" and c == "id")}
            names = [c for c in kinds if c in found[0]]
            marks = ", ".join(
                f"${i}::text::tsvector" if kinds[c] == "tsvector" else f"${i}" for i, c in enumerate(names, 1)
            )
            await conn.executemany(
                f"INSERT INTO {table} ({', '.join(names)}) VALUES ({marks})",
                [[_typed(row[c], kinds[c]) for c in names] for row in found],
            )
    await conn.execute(
        "UPDATE conversation SET origin = $2 WHERE workspace_id = $1 AND origin <> ''", UUID(workspace["id"]), web_url
    )
    return UUID(workspace["id"])


async def _types(conn: Conn, table: str) -> list[tuple[str, str]]:
    rows = await conn.fetch(
        "SELECT column_name, udt_name FROM information_schema.columns WHERE table_schema = 'public' AND table_name = $1 ORDER BY ordinal_position",
        table,
    )
    return [(r["column_name"], r["udt_name"]) for r in rows]


def _typed(value: Any, kind: str) -> Any:
    if value is None:
        return None
    if kind == "uuid":
        return UUID(value)
    if kind == "timestamptz":
        return datetime.fromisoformat(value)
    if kind == "vector":
        return np.frombuffer(base64.b64decode(value), dtype="<f4")
    if kind == "numeric":
        return Decimal(value)
    return value
