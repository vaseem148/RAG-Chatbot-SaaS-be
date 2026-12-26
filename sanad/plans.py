"""The limits of each plan. They are counted in the database, never in memory.

No payment provider is connected: the owner can switch the plan, and nothing is charged.
"""

from dataclasses import asdict, dataclass
from typing import Any
from uuid import UUID

from sanad.core.db import Conn, Database
from sanad.core.errors import LimitReached


@dataclass(frozen=True)
class Plan:
    name: str
    price_usd: int
    bots: int
    sources: int
    answers: int  # per calendar month
    site_pages: int  # of one website
    members: int
    passages: int  # per bot; the exact search stays fast up to here (see scripts/bench_search.py)


PLANS = {
    "free": Plan("Free", 0, 1, 10, 200, 25, 2, 2_000),
    "team": Plan("Team", 39, 5, 100, 5_000, 200, 10, 20_000),
    "business": Plan("Business", 149, 25, 1_000, 50_000, 500, 100, 50_000),
}


async def usage(db: Database | Conn, workspace_id: UUID) -> dict[str, Any]:
    row = await db.fetchrow(
        """SELECT w.plan,
             (SELECT count(*) FROM bot WHERE workspace_id = w.id) AS bots,
             (SELECT count(*) FROM source WHERE workspace_id = w.id) AS sources,
             (SELECT count(*) FROM member WHERE workspace_id = w.id) AS members,
             (SELECT count(*) FROM message m WHERE m.workspace_id = w.id AND m.role = 'bot'
                AND m.created_at >= date_trunc('month', now() + make_interval(mins => w.utc_offset_min))
                                    - make_interval(mins => w.utc_offset_min)) AS answers
           FROM workspace w WHERE w.id = $1""",
        workspace_id,
    )
    assert row is not None
    plan = PLANS[row["plan"]]
    return {"plan": row["plan"], "limits": asdict(plan),
            "used": {k: row[k] for k in ("bots", "sources", "members", "answers")}}  # fmt: skip


async def require(db: Database | Conn, workspace_id: UUID, what: str, more: int = 1) -> Plan:
    """Raise when the workspace has no room for `more` bots, sources, members or answers."""
    state = await usage(db, workspace_id)
    limit, used = state["limits"][what], state["used"][what]
    if used + more > limit:
        name = {"bots": "bots", "sources": "sources", "members": "people", "answers": "answers this month"}[what]
        raise LimitReached(
            f"The {state['limits']['name']} plan includes {limit:,} {name}. Change the plan in Setup to add more.",
            {"what": what, "limit": limit, "used": used},
        )
    return PLANS[state["plan"]]
