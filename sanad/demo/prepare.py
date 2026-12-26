"""Make the demo template: `python -m sanad.demo.prepare`.

Everything in it comes out of the real engine. The documents are read, the conflicts are found, and every
question below is really asked once; the conversations of the last thirty days are then drawn from these
answers. Only the visitors, their timing and the sentences of the team are written by hand.
"""

import asyncio
import json
import random
import shutil
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

import numpy as np

from sanad import exams, timetable
from sanad.chat import asker_for
from sanad.core.config import ROOT, Settings
from sanad.core.db import Conn, Database, Row, migrate, resolve_database_url
from sanad.core.events import EventHub
from sanad.core.fetch import Fetcher
from sanad.core.jobs import JobRunner
from sanad.core.logging import configure_logging
from sanad.core.ratelimit import RateLimiter
from sanad.demo import build, clone
from sanad.engine import lang
from sanad.engine.answer import Answer, answer
from sanad.engine.claude import Claude
from sanad.engine.models import LocalModels
from sanad.services import Services
from sanad.workspaces import make_bot

DAYS = 30
CONVERSATIONS = 420
WITH_TRACE = 60  # the newest answers keep the record of their search
TEAM = (
    ("Meera Krishnan", "meera", "owner"),
    ("Arun Prasad", "arun", "admin"),
    ("Divya Raman", "divya", "agent"),
    ("Farid Khan", "farid", "viewer"),
)


@dataclass
class Asked:
    """A question with the real answer, and how often visitors ask it."""

    question: str
    language: str
    weight: float
    follow: str = ""
    done: Answer = field(default_factory=lambda: Answer("en"))


async def open_app() -> Services:
    configure_logging("WARNING")
    folder = ROOT / ".cache" / "demo-pg"
    if folder.exists():
        await asyncio.to_thread(shutil.rmtree, folder)
    settings = Settings(env="test", database_url=None, embedded_pg_dir=str(folder), ai="off")
    url = await asyncio.to_thread(resolve_database_url, settings)
    await migrate(url)
    db = Database(url)
    await db.open()
    models = LocalModels(settings.models_dir, settings.threads)
    await models.prepare()
    app = Services(
        settings, db, models, Claude(settings), EventHub(url), JobRunner(db), Fetcher(private=True), RateLimiter()
    )
    timetable.register(app)
    return app


async def company(app: Services) -> tuple[Row, Row, dict[str, UUID]]:
    people: dict[str, UUID] = {}
    async with app.db.transaction() as conn:
        workspace = await conn.fetchval(
            "INSERT INTO workspace (name, kind, plan) VALUES ('Kuruvi Fibre', 'template', 'team') RETURNING id"
        )
        for number, (name, first, role) in enumerate(TEAM):
            person = await conn.fetchval(
                # The same ids in every version: running demos keep their colleagues when the template changes.
                "INSERT INTO account (id, name, email) VALUES ($1, $2, $3) RETURNING id",
                uuid5(NAMESPACE_DNS, f"{first}.kuruvi.example"),
                name,
                f"{first}@kuruvi.example",
            )
            people[first] = person
            await conn.execute(
                "INSERT INTO member VALUES ($1, $2, $3, now() - make_interval(days => $4))",
                workspace, person, role, 200 - 30 * number,
            )  # fmt: skip
        customers = await make_bot(conn, workspace, "Customer help", company="Kuruvi Fibre")
        staff = await make_bot(conn, workspace, "Staff handbook", purpose="internal", company="Kuruvi Fibre")
        hours = {"days": [0, 1, 2, 3, 4, 5], "from": "09:00", "to": "19:00"}
        await conn.execute(
            """UPDATE bot SET greeting = $2, suggestions = $3, look = $4, contact = $5, created_at = now() - interval '61 days',
                      allowed_sites = '{www.kuruvi.example}' WHERE id = $1""",
            customers["id"], "Hello! Ask me about plans, bills, moving house or your router.",
            ["How long does a refund take?", "The fibre light is blinking red", "வீடு மாறினால் என்ன செய்வது?"],
            {"colour": "#0b6e4f", "side": "right", "launcher": "Ask us", "corners": "soft"},
            {"company": "Kuruvi Fibre", "person": True, "hours": hours},
        )  # fmt: skip
        await conn.execute(
            """UPDATE bot SET greeting = 'Ask me what is written in the staff handbook.', strictness = 'careful',
                      suggestions = '["How many days of casual leave do I get?", "Who approves travel?"]',
                      created_at = now() - interval '44 days' WHERE id = $1""",
            staff["id"],
        )
    rows = [await app.db.fetchrow("SELECT * FROM bot WHERE id = $1", b["id"]) for b in (customers, staff)]
    assert rows[0] is not None
    assert rows[1] is not None
    return rows[0], rows[1], people


def questions() -> list[Asked]:
    """The weights are guesses about a small internet provider: refunds, moving and faults lead."""
    data = json.loads((ROOT / "demo" / "src" / "visitors.json").read_text(encoding="utf-8"))
    return [
        Asked(q["q"], q.get("lang", lang.detect(q["q"])), float(q.get("weight", 1)), q.get("then", "")) for q in data
    ]


async def ask_all(app: Services, bot: Row, pool: list[Asked]) -> None:
    for item in pool:
        async for event in answer(
            app.db, app.models, None, asker_for(bot, visitor=True), item.question, default_language=item.language
        ):
            if isinstance(event, Answer):
                item.done = event


# --- Thirty days ---------------------------------------------------------------------------------

_HOURS = [1, 1, 0.5, 0.3, 0.3, 0.6, 1.5, 3, 5, 8, 9, 9, 8, 7, 7, 7.5, 8, 9, 11, 13, 14, 12, 7, 3]
PAGES = (
    ("/index.html", 5), ("/help/pay-your-bill.html", 4), ("/help/slow-internet.html", 3), ("/help/no-internet.html", 3),
    ("/help/papers.html", 2), ("/help/shops.html", 1), ("/help/refer-a-friend.html", 1),
)  # fmt: skip
VISITORS = (
    "Kavitha S",
    "Ramesh Kumar",
    "Fathima N",
    "Joseph Raj",
    "Anitha",
    "Suresh B",
    "Lakshmi V",
    "Imran",
    "Deepa M",
)
REPLIES = {
    "senior": (
        "Is there a discount for senior citizens?",
        "Hello, this is Arun. We don't have one yet, I'm sorry. Nest 50 at ₹499 is what most of our older customers take.",
        "ok thank you for telling clearly",
    ),
    "office": (
        "Do you have a plan for offices?",
        "Hello, Divya here. How many people work in your office? We can do a fixed address and Nest Giga for small offices.",
        "8 people, in Velachery",
    ),
}


def moments(rng: random.Random, now: datetime) -> list[datetime]:
    """Starts of the conversations: more in the evening, fewer at night, growing slowly over the month."""
    zone = timedelta(minutes=330)
    today = (now + zone).replace(hour=0, minute=0, second=0, microsecond=0)
    out: list[datetime] = []
    while len(out) < CONVERSATIONS:
        day = rng.choices(range(DAYS), [1.0 + 0.9 * i / DAYS for i in range(DAYS)])[0]
        hour = rng.choices(range(24), _HOURS)[0]
        at = today - timedelta(days=DAYS - 1 - day) + timedelta(hours=hour, seconds=rng.uniform(0, 3599)) - zone
        if at < now - timedelta(minutes=9):
            out.append(at)
    return sorted(out)


class Diary:
    """Writes the messages of one conversation with times of their own."""

    def __init__(self, conn: Conn, bot: Row, rng: random.Random, number: int, at: datetime, language: str) -> None:
        self.conn, self.bot, self.rng, self.number, self.start = conn, bot, rng, number, at
        self.id, self.at, self.seq, self.language = uuid4(), at, 0, language
        self.values: dict[str, Any] = {"status": "bot", "questions": 0, "unknowns": 0, "rating": None}

    async def open(self, subject: str) -> None:
        page = self.rng.choices([p for p, _ in PAGES], [w for _, w in PAGES])[0]
        await self.conn.execute(
            """INSERT INTO conversation (id, workspace_id, bot_id, no, visitor_hash, origin, page_url, language, subject, created_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)""",
            self.id, self.bot["workspace_id"], self.bot["id"], self.number, uuid4().hex + uuid4().hex, clone.WEBSITE, clone.WEBSITE + page, self.language,
            subject[:140], self.start,
        )  # fmt: skip

    async def say(self, role: str, text: str, *, seconds: float = 0, **more: Any) -> UUID:
        self.at += timedelta(seconds=seconds or self.rng.uniform(1, 3))
        self.seq += 1
        values = {
            "id": uuid4(), "workspace_id": self.bot["workspace_id"], "bot_id": self.bot["id"], "conversation_id": self.id,
            "seq": self.seq, "role": role, "text": text, "language": self.language, "created_at": self.at, **more,
        }  # fmt: skip
        marks = ", ".join(f"${i}" for i in range(1, len(values) + 1))
        await self.conn.execute(f"INSERT INTO message ({', '.join(values)}) VALUES ({marks})", *values.values())
        found: UUID = values["id"]
        return found

    async def ask(self, item: Asked, *, trace: bool) -> None:
        self.language = item.done.language
        await self.say("visitor", item.question, seconds=0.2 if self.seq == 0 else self.rng.uniform(14, 90))
        done = item.done
        rating, note = None, ""
        if done.outcome != "chat" and self.rng.random() < 0.16:
            good = self.rng.random() < (0.93 if done.outcome == "answered" else 0.35)
            rating = 1 if good else -1
            note = "" if good else self.rng.choice(["", "", "not what I asked", "please add this", "badhil illa"])
            self.values["rating"] = min(rating, self.values["rating"] or 1)
        await self.say(
            "bot", done.text, seconds=self.rng.uniform(0.4, 1.6), parts=done.parts, citations=done.citations,
            outcome=done.outcome, writer=done.writer, trace=done.trace if trace else None,
            ms=max(120, round(done.ms * self.rng.uniform(0.8, 1.3))), rating=rating, rating_note=note,
        )  # fmt: skip
        self.values["questions"] += done.outcome != "chat"
        self.values["unknowns"] += done.outcome == "unknown"

    async def close(self) -> None:
        v = self.values
        await self.conn.execute(
            """UPDATE conversation SET last_message_at = $2, language = $3, status = $4, questions = $5, unknowns = $6, rating = $7,
                      visitor_name = $8, visitor_email = $9, assigned_to = $10, unread = $11, waiting_since = $12 WHERE id = $1""",
            self.id, self.at, self.language, v["status"], v["questions"], v["unknowns"], v["rating"], v.get("name", ""),
            v.get("email", ""), v.get("person"), v.get("unread", False), v.get("waiting"),
        )  # fmt: skip


async def month(
    conn: Conn, bot: Row, pool: list[Asked], people: dict[str, UUID], now: datetime
) -> list[tuple[Asked, UUID, datetime]]:
    """Returns the questions that stayed without an answer."""
    rng = random.Random(4021)
    weights = [a.weight for a in pool]
    by_text = {a.question: a for a in pool}
    starts = moments(rng, now)
    open_questions: list[tuple[Asked, UUID, datetime]] = []
    for number, at in enumerate(starts, start=1):
        item = rng.choices(pool, weights)[0]
        diary = Diary(conn, bot, rng, number, at, item.language)
        await diary.open(item.question)
        recent = number > len(starts) - WITH_TRACE
        for turn in range(rng.choices([1, 2, 3, 4], [58, 27, 11, 4])[0]):
            if turn:
                same = [a for a in pool if a.language == item.language and a.question != item.question]
                item = by_text.get(item.follow) or rng.choices(same, [a.weight for a in same])[0]
            await diary.ask(item, trace=recent)
            if item.done.outcome == "unknown":
                open_questions.append((item, diary.id, diary.at))
        if number % 37 == 5 and diary.values["unknowns"]:
            await _person_answers(diary, people, rng)
        diary.values["unread"] = number > len(starts) - 6
        await diary.close()
    number = len(starts)
    for key, minutes, who in (("office", 47, "divya"), ("senior", 6, "")):
        number += 1
        question, reply, thanks = REPLIES[key]
        diary = Diary(conn, bot, rng, number, now - timedelta(minutes=minutes), "en")
        await diary.open(question)
        await diary.ask(by_text[question], trace=True)
        open_questions.append((by_text[question], diary.id, diary.at))
        said = lang.say("en", "person")
        await diary.say("visitor", "Can I talk to a person?", seconds=22)
        await diary.say("bot", said, parts=[{"k": "say", "t": said, "ask": ""}], outcome="handoff", writer="phrase")
        if who:
            first = next(name for name, login, _ in TEAM if login == who)
            await diary.say(
                "event", f"{first.split()[0]} joined the chat", seconds=70, author_id=people[who], author_name=first
            )
            await diary.say("person", reply, seconds=35, author_id=people[who], author_name=first, writer="person")
            await diary.say("visitor", thanks, seconds=50)
            diary.values |= {"status": "person", "person": people[who], "name": "Ramesh Kumar", "unread": True}
        else:
            diary.values |= {"status": "waiting", "waiting": diary.at, "name": "Kavitha S", "unread": True}
        await diary.close()
    await conn.execute("UPDATE workspace SET conversation_no = $2 WHERE id = $1", bot["workspace_id"], number)
    return open_questions


async def _person_answers(diary: Diary, people: dict[str, UUID], rng: random.Random) -> None:
    """Some visitors left their address, and somebody wrote back."""
    name = rng.choice(VISITORS)
    who = rng.choice(["arun", "divya"])
    full = next(n for n, login, _ in TEAM if login == who)
    said = lang.say(diary.language, "person")
    await diary.say(
        "bot", said, seconds=30, parts=[{"k": "say", "t": said, "ask": ""}], outcome="handoff", writer="phrase"
    )
    await diary.say("event", f"{full.split()[0]} joined the chat", seconds=140, author_id=people[who], author_name=full)
    await diary.say(
        "person", "Hello, I have looked it up for you and sent the details to your email address. Is there anything else?",
        seconds=160, author_id=people[who], author_name=full, writer="person",
    )  # fmt: skip
    await diary.say("visitor", rng.choice(["thanks", "ok thanks", "super, nandri", "no, that's all"]), seconds=60)
    await diary.say("event", f"{full.split()[0]} closed the chat", seconds=40, author_id=people[who], author_name=full)
    login = name.split()[0].lower()
    diary.values |= {"status": "closed", "person": people[who], "name": name, "email": f"{login}@mail.example"}


async def group_gaps(conn: Conn, bot: Row, asked: list[tuple[Asked, UUID, datetime]], people: dict[str, UUID]) -> None:
    """The same grouping as `gaps.remember`, with the times of the month."""
    from sanad.gaps import SAME_QUESTION

    groups: list[dict[str, Any]] = []
    for item, talk, at in sorted(asked, key=lambda a: a[2]):
        vector = np.asarray(item.done.vector)
        best = max(groups, key=lambda g: float(g["vector"] @ vector), default=None)
        if best is None or float(best["vector"] @ vector) < SAME_QUESTION:
            best = {"vector": vector, "item": item, "asked": []}
            groups.append(best)
        best["asked"].append((item, talk, at))
    for number, group in enumerate(groups, start=1):
        item, asks = group["item"], group["asked"]
        ignored = "weather" in item.question or "Bitcoin" in item.question
        gap = await conn.fetchval(
            """INSERT INTO gap (workspace_id, bot_id, no, question, language, embedding, times, closest, first_asked_at, last_asked_at,
                                status, settled_by, settled_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) RETURNING id""",
            bot["workspace_id"], bot["id"], number, item.question, item.language, group["vector"], len(asks), item.done.closest,
            asks[0][2], asks[-1][2], "ignored" if ignored else "open", people["divya"] if ignored else None,
            asks[-1][2] if ignored else None,
        )  # fmt: skip
        await conn.executemany(
            """INSERT INTO gap_question (workspace_id, gap_id, conversation_id, question, language, created_at)
               VALUES ($1, $2, $3, $4, $5, $6)""",
            [(bot["workspace_id"], gap, talk, i.question, i.language, at) for i, talk, at in asks],
        )
    await conn.execute("UPDATE workspace SET gap_no = $2 WHERE id = $1", bot["workspace_id"], len(groups))


# --- Exams ---------------------------------------------------------------------------------------


async def hold_exams(app: Services, bot: Row, people: dict[str, UUID]) -> None:
    """Three real runs: without the website and the written answers, helpful instead of balanced, and today."""
    items = json.loads((ROOT / "demo" / "src" / "exam.json").read_text(encoding="utf-8"))
    for order, item in enumerate(items, start=1):
        await app.db.execute(
            """INSERT INTO exam_question (workspace_id, bot_id, ord, question, language, expect, must_say, created_at)
               VALUES ($1, $2, $3, $4, $5, $6, $7, now() - interval '40 days')""",
            bot["workspace_id"], bot["id"], order, item["q"], item.get("lang", "en"), item.get("expect", "answer"), item.get("say", []),
        )  # fmt: skip
    small = "UPDATE passage SET live = $2 WHERE bot_id = $1 AND source_id IN (SELECT id FROM source WHERE bot_id = $1 AND kind IN ('site', 'qa'))"
    plan = (
        (33, "Started by Arun Prasad", "balanced", False),
        (19, "The knowledge changed", "helpful", True),
        (3, "Started by Meera Krishnan", "balanced", True),
    )
    for days, reason, strictness, everything in plan:
        await app.db.execute(small, bot["id"], everything)
        await app.db.execute("UPDATE bot SET strictness = $2 WHERE id = $1", bot["id"], strictness)
        fresh: Any = await app.db.fetchrow("SELECT * FROM bot WHERE id = $1", bot["id"])
        async with app.db.transaction() as conn:
            run = await exams.start(conn, fresh, reason, people["arun"], "quote")
        await app.jobs.drain()
        await app.db.execute(
            """UPDATE exam_run SET started_at = started_at - make_interval(days => $2), finished_at = finished_at - make_interval(days => $2)
               WHERE id = $1""",
            run, days,
        )  # fmt: skip
        row: Any = await app.db.fetchrow("SELECT * FROM exam_run WHERE id = $1", run)
        print(f"exam {row['no']} ({strictness}): {row['passed']} of {row['total']}")


RECORDS = (
    (61, "meera", "Created a bot", "Customer help"), (61, "meera", "Added a file", "plans-and-prices.pdf"),
    (60, "meera", "Invited", "arun@kuruvi.example as admin"), (52, "arun", "Added a file", "router-guide.pdf"),
    (48, "arun", "Added a website", "www.kuruvi.example"), (44, "meera", "Created a bot", "Staff handbook"),
    (31, "arun", "Changed Customer help", "suggested questions, look"), (20, "arun", "Changed Customer help", "how sure it has to be"),
    (19, "meera", "Changed Customer help", "how sure it has to be"), (12, "divya", "Wrote an answer", "Is there a student discount?"),
    (5, "arun", "Changed Customer help", "allowed websites"), (2, "divya", "Wrote an answer", "Do your technicians come on Sundays?"),
)  # fmt: skip


async def finish(app: Services, bots: tuple[Row, Row], people: dict[str, UUID], address: str) -> None:
    """Real addresses instead of the server on this machine, and dates that fit the story."""
    customers = bots[0]
    async with app.db.transaction() as conn:
        for sql in (
            "UPDATE source SET url = replace(url, $1, $2)",
            "UPDATE source_page SET url = replace(url, $1, $2)",
            "UPDATE message SET citations = replace(citations::text, $1, $2)::jsonb",
            "UPDATE gap SET closest = replace(closest::text, $1, $2)::jsonb",
            "UPDATE exam_result SET text = replace(text, $1, $2)",
        ):
            await conn.execute(sql, f"{address}/kuruvi", clone.WEBSITE)
        await conn.execute(
            """UPDATE source SET added_by = CASE WHEN no % 3 = 0 THEN $1::uuid ELSE $2::uuid END,
                      created_at = now() - make_interval(days => 62 - 4 * no), read_at = now() - make_interval(days => greatest(1, 60 - 4 * no))""",
            people["meera"], people["arun"],
        )  # fmt: skip
        await conn.execute("UPDATE source SET read_at = now() - interval '20 hours' WHERE kind IN ('site', 'qa')")
        await conn.execute(
            "UPDATE qa SET written_by = $1, created_at = now() - interval '12 days', updated_at = now() - interval '12 days'",
            people["divya"],
        )
        await conn.execute("UPDATE conflict SET created_at = now() - interval '20 hours'")
        names = {login: name for name, login, _ in TEAM}
        for days, who, action, target in RECORDS:
            await conn.execute(
                """INSERT INTO audit (workspace_id, account_id, who, action, target, created_at)
                   VALUES ($1, $2, $3, $4, $5, now() - make_interval(days => $6, mins => $7))""",
                customers["workspace_id"], people[who], names[who], action, target, days, days * 13,
            )  # fmt: skip


async def main() -> None:
    clock = time.perf_counter()
    app = await open_app()
    try:
        customers, staff, people = await company(app)
        address = await build.add_customer_sources(app, customers, by=people["meera"])
        await build.add_staff_sources(app, staff, by=people["arun"])
        failed = await app.db.fetch("SELECT title, error FROM source WHERE status <> 'ready'")
        assert not failed, [dict(f) for f in failed]
        print(f"sources read, {time.perf_counter() - clock:.0f} s")
        pool = questions()
        await ask_all(app, customers, pool)
        print(Counter(a.done.outcome for a in pool), f"{time.perf_counter() - clock:.0f} s")
        await hold_exams(app, customers, people)
        now = datetime.now(UTC)
        async with app.db.transaction() as conn:
            open_questions = await month(conn, customers, pool, people, now)
            await group_gaps(conn, customers, open_questions, people)
        await finish(app, (customers, staff), people, address)
        async with app.db.transaction() as conn:
            await conn.execute("UPDATE workspace SET created_at = $2 WHERE id = $1", customers["workspace_id"], now)
            await clone.export(conn, customers["workspace_id"], clone.FILE)
        print(f"{clone.FILE.name}: {clone.FILE.stat().st_size / 1e6:.1f} MB, {time.perf_counter() - clock:.0f} s")
    finally:
        app.models.close()  # type: ignore[attr-defined]
        await app.db.close()


if __name__ == "__main__":
    asyncio.run(main())
