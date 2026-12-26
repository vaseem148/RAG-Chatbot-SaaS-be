"""The demo is shipped as a file. Every visitor gets a copy of their own."""

import json
from datetime import UTC, datetime, timedelta

from conftest import WEB

from sanad.demo import clone
from sanad.services import Services
from sanad.timetable import expired


async def test_two_visitors_get_two_companies(services: Services) -> None:
    db = services.db
    await clone.load(db, WEB)
    await clone.load(db, WEB)  # a second start changes nothing
    assert await db.fetchval("SELECT count(*) FROM workspace") == 2  # the template and the public website
    async with db.transaction() as conn:
        first, _ = await clone.for_visitor(conn, services.settings)
        second, account = await clone.for_visitor(conn, services.settings)
    template = await db.fetchval("SELECT id FROM workspace WHERE kind = 'template'")
    for table in clone.TABLES:
        counts = [
            await db.fetchval(f"SELECT count(*) FROM {table} WHERE workspace_id = $1", w)
            for w in (template, first, second)
        ]
        assert counts[0] > 0, table
        assert counts[1:] == [counts[0], counts[0]], table

    # Nothing of one copy points into another one.
    for child, column, parent in (
        ("message", "conversation_id", "conversation"), ("passage", "source_id", "source"), ("gap_question", "gap_id", "gap"),
        ("exam_result", "run_id", "exam_run"), ("conversation", "bot_id", "bot"),
    ):  # fmt: skip
        strays = await db.fetchval(
            f"SELECT count(*) FROM {child} c JOIN {parent} p ON p.id = c.{column} WHERE p.workspace_id <> c.workspace_id"
        )
        assert strays == 0, child

    owner = await db.fetchval("SELECT account_id FROM member WHERE workspace_id = $1 AND role = 'owner'", second)
    assert owner == account
    newest = await db.fetchval("SELECT max(created_at) FROM message WHERE workspace_id = $1", second)
    assert timedelta(0) < datetime.now(UTC) - newest < timedelta(hours=1)


async def test_a_new_version_leaves_running_demos_alone(services: Services) -> None:
    db = services.db
    await clone.load(db, WEB)
    async with db.transaction() as conn:
        workspace, _ = await clone.for_visitor(conn, services.settings)
    await clone.load(db, "https://sanad.example")
    assert await db.fetchval("SELECT count(*) FROM member WHERE workspace_id = $1", workspace) == 4
    assert await db.fetchval("SELECT count(*) FROM workspace WHERE kind = 'template'") == 1


async def test_the_public_website_has_its_own_bot(services: Services) -> None:
    await clone.load(services.db, WEB)
    bot = await services.db.fetchrow("SELECT * FROM bot WHERE public_key = $1", clone.PUBLIC_KEY)
    assert bot is not None
    assert await services.db.fetchval("SELECT count(*) FROM conversation WHERE bot_id = $1", bot["id"]) == 0
    assert await services.db.fetchval("SELECT count(*) FROM passage WHERE bot_id = $1", bot["id"]) > 100


async def test_links_lead_to_the_website_of_the_demo(services: Services) -> None:
    db = services.db
    await clone.load(db, WEB)
    assert await db.fetchval("SELECT count(*) FROM source_page WHERE url LIKE $1", f"{WEB}/kuruvi/%") > 0
    assert await db.fetchval("SELECT count(*) FROM source_page WHERE url LIKE '%www.kuruvi.example%'") == 0
    assert await db.fetchval("SELECT count(*) FROM bot_site WHERE origin = $1 AND allowed", WEB) == 1


async def test_a_copy_disappears_with_its_account(services: Services) -> None:
    db = services.db
    await clone.load(db, WEB)
    before = await db.fetchval("SELECT count(*) FROM account")
    async with db.transaction() as conn:
        workspace, _ = await clone.for_visitor(conn, services.settings)
    await db.execute("UPDATE workspace SET expires_at = now() - interval '1 minute' WHERE id = $1", workspace)
    await expired(services)
    assert await db.fetchval("SELECT count(*) FROM workspace WHERE id = $1", workspace) == 0
    assert await db.fetchval("SELECT count(*) FROM account") == before


def test_nothing_of_this_machine_is_in_the_file() -> None:
    import zipfile

    with zipfile.ZipFile(clone.FILE) as z:
        names = [n for n in z.namelist() if n.endswith(".jsonl")]
        text = "".join(z.read(n).decode() for n in names)
    assert "localhost" not in text
    assert "Users" not in text
    people = {
        json.loads(line)["email"] for line in zipfile.ZipFile(clone.FILE).read("account.jsonl").decode().splitlines()
    }
    assert all(email.endswith("@kuruvi.example") for email in people)
