"""Making a workspace with its first bot. The sign-up, an invited person and the demo all start here."""

from typing import Any
from uuid import UUID

from sanad.core.db import Conn, Row
from sanad.core.security import new_public_key

LOOK = {"colour": "#1a62d6", "side": "right", "launcher": "Ask us", "corners": "soft"}
GREETING = "Hello! Ask me anything. I show you where every answer is written."


async def make_workspace(conn: Conn, name: str, owner: UUID, *, utc_offset_min: int = 330) -> Row:
    row: Row = await conn.fetchrow(
        "INSERT INTO workspace (name, utc_offset_min) VALUES ($1, $2) RETURNING *", name, utc_offset_min
    )
    await conn.execute("INSERT INTO member (workspace_id, account_id, role) VALUES ($1, $2, 'owner')", row["id"], owner)
    await make_bot(conn, row["id"], "Customer help", company=name)
    return row


async def make_bot(conn: Conn, workspace_id: UUID, name: str, *, purpose: str = "public", company: str = "") -> Row:
    contact: dict[str, Any] = {"company": company, "person": True}
    row: Row = await conn.fetchrow(
        """INSERT INTO bot (workspace_id, public_key, name, purpose, greeting, look, contact)
           VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING *""",
        workspace_id, new_public_key(), name, purpose, GREETING, LOOK, contact,
    )  # fmt: skip
    return row
