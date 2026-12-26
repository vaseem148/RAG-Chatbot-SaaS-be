"""Conversations: what happens around a question.

A conversation belongs to the bot until a visitor asks for a person or somebody of the team steps in.
Then the bot is silent, and messages go both ways through the same stream of events. Every question,
answer and event is stored before anybody is told about it.
"""

import asyncio
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import structlog

from sanad import gaps, plans, webhooks
from sanad.core.db import Conn, Row
from sanad.core.errors import AppError, Invalid, LimitReached
from sanad.core.events import publish
from sanad.engine import lang
from sanad.engine.answer import Answer, Asker, Event, answer
from sanad.engine.text import clean, shorten
from sanad.services import Services

log = structlog.get_logger("chat")

LONGEST_QUESTION = 1_000
ANSWERING_SECONDS = 60  # a person counts as here when they were seen this recently


@dataclass
class Saved:
    """A message as the browser gets it."""

    row: dict[str, Any]


def tidy_question(text: str) -> str:
    text = clean(text)
    if not text:
        raise Invalid("Please write a question.")
    if len(text) > LONGEST_QUESTION:
        raise Invalid(f"Questions can have up to {LONGEST_QUESTION} characters.")
    return text


def asker_for(bot: Row, *, visitor: bool) -> Asker:
    return Asker(bot["id"], company_of(bot), bot["strictness"], bot["instructions"], visitor)


def company_of(bot: Row) -> str:
    return str(bot["contact"].get("company") or bot["name"])


async def open_conversation(
    conn: Conn,
    bot: Row,
    *,
    channel: str = "widget",
    visitor_hash: str = "",
    origin: str = "",
    page_url: str = "",
    subject: str = "",
    language: str = "en",
) -> Row:
    number = await conn.fetchval(
        "UPDATE workspace SET conversation_no = conversation_no + 1 WHERE id = $1 RETURNING conversation_no",
        bot["workspace_id"],
    )
    row: Row = await conn.fetchrow(
        """INSERT INTO conversation (workspace_id, bot_id, no, channel, visitor_hash, origin, page_url, subject, language)
           VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) RETURNING *""",
        bot["workspace_id"], bot["id"], number, channel, visitor_hash, origin[:300], page_url[:600], shorten(subject, 140), language,
    )  # fmt: skip
    return row


async def add_message(conn: Conn, conversation_id: UUID, role: str, text: str, **more: Any) -> dict[str, Any]:
    """Store a message with the next number of its conversation. The row lock keeps the numbers in order."""
    talk = await conn.fetchrow(
        "SELECT id, workspace_id, bot_id FROM conversation WHERE id = $1 FOR UPDATE", conversation_id
    )
    number = await conn.fetchval(
        "SELECT coalesce(max(seq), 0) + 1 FROM message WHERE conversation_id = $1", conversation_id
    )
    values = {
        "workspace_id": talk["workspace_id"], "conversation_id": conversation_id, "bot_id": talk["bot_id"], "seq": number,
        "role": role, "text": text, **more,
    }  # fmt: skip
    names = ", ".join(values)
    marks = ", ".join(f"${i}" for i in range(1, len(values) + 1))
    row = await conn.fetchrow(f"INSERT INTO message ({names}) VALUES ({marks}) RETURNING *", *values.values())
    if role != "note":
        await conn.execute(
            "UPDATE conversation SET last_message_at = now(), unread = unread OR $2 WHERE id = $1",
            conversation_id, role == "visitor",
        )  # fmt: skip
    await publish(conn, talk["workspace_id"], "message", conversation=conversation_id, message=row["id"], role=role)
    if role != "note":
        await publish(conn, conversation_id, "message", message=row["id"], role=role)
    return dict(row)


def message_view(row: Any, *, inside: bool) -> dict[str, Any]:
    """`inside`: for the team. Visitors do not get traces, costs and notes."""
    out = {
        "id": row["id"], "seq": row["seq"], "role": row["role"], "text": row["text"], "language": row["language"],
        "author": row["author_name"], "parts": row["parts"], "citations": row["citations"], "outcome": row["outcome"],
        "writer": row["writer"], "rating": row["rating"], "at": row["created_at"],
    }  # fmt: skip
    if inside:
        out |= {
            "ratingNote": row["rating_note"], "ms": row["ms"], "tokensIn": row["tokens_in"], "tokensOut": row["tokens_out"],
            "costUsd": float(row["cost_usd"]), "hasTrace": row["trace"] is not None,
        }  # fmt: skip
    return out


async def recent(conn: Any, conversation_id: UUID, limit: int = 6) -> list[tuple[str, str]]:
    rows = await conn.fetch(
        """SELECT role, text FROM message WHERE conversation_id = $1 AND role IN ('visitor', 'bot') ORDER BY seq DESC LIMIT $2""",
        conversation_id, limit,
    )  # fmt: skip
    return [(r["role"], r["text"]) for r in reversed(rows)]


async def ask(app: Services, bot: Row, conversation: Row, question: str) -> AsyncIterator[Event | Saved]:
    """Store the question, answer it, store the answer. A person who took over answers instead of the bot."""
    inside = conversation["channel"] == "playground"
    if not app.models.ready:
        raise AppError("MODELS_LOADING", "Sanad is still starting. Please try again in a minute.", 503)
    history = await recent(app.db, conversation["id"])
    language = lang.detect(question, conversation["language"])
    async with app.db.transaction() as conn:
        asked = await add_message(conn, conversation["id"], "visitor", question, language=language)
        await conn.execute(
            "UPDATE conversation SET language = $2, subject = CASE WHEN subject = '' THEN $3 ELSE subject END WHERE id = $1",
            conversation["id"], language, shorten(question, 140),
        )  # fmt: skip
        status = await conn.fetchval("SELECT status FROM conversation WHERE id = $1", conversation["id"])
        if status == "closed":
            await conn.execute("UPDATE conversation SET status = 'bot' WHERE id = $1", conversation["id"])
    yield Saved(message_view(asked, inside=inside))
    if status in ("waiting", "person"):
        return

    try:
        await plans.require(app.db, bot["workspace_id"], "answers")
    except LimitReached:
        yield Saved(message_view(await _say(app, conversation, bot, language, "limit"), inside=inside))
        return

    done: Answer | None = None
    try:
        async for event in answer(
            app.db, app.models, app.claude, asker_for(bot, visitor=not inside), question, history=history, default_language=conversation["language"],
        ):  # fmt: skip
            if isinstance(event, Answer):
                done = event
            else:
                yield event
    except (asyncio.CancelledError, GeneratorExit):
        raise
    except Exception:
        log.exception("answer_failed", bot=str(bot["id"]))
        yield Saved(message_view(await _say(app, conversation, bot, language, "error"), inside=inside))
        return
    assert done is not None
    if done.outcome == "handoff":
        async with app.db.transaction() as conn:
            message = await call_person(conn, app, bot, conversation["id"], language)
        yield Saved(message_view(message, inside=inside))
        return
    async with app.db.transaction() as conn:
        message = await store_answer(conn, conversation["id"], done)
        if done.outcome == "unknown" and conversation["channel"] != "playground":
            await gaps.remember(conn, bot, conversation["id"], question, done)
    if done.outcome == "unknown" and conversation["channel"] != "playground":
        app.jobs.wake()
    yield Saved(message_view(message, inside=inside))


async def store_answer(conn: Conn, conversation_id: UUID, done: Answer) -> dict[str, Any]:
    message = await add_message(
        conn, conversation_id, "bot", done.text, language=done.language, parts=done.parts, citations=done.citations,
        outcome=done.outcome, writer=done.writer, trace=done.trace or None, ms=done.ms, tokens_in=done.bill.tokens_in,
        tokens_out=done.bill.tokens_out, cost_usd=round(done.bill.cost_usd, 6),
    )  # fmt: skip
    if done.outcome != "chat":
        await conn.execute(
            "UPDATE conversation SET questions = questions + 1, unknowns = unknowns + $2 WHERE id = $1",
            conversation_id, int(done.outcome == "unknown"),
        )  # fmt: skip
    return message


async def _say(app: Services, conversation: Row, bot: Row, language: str, key: str) -> dict[str, Any]:
    text = lang.say(language, key, name=company_of(bot))
    async with app.db.transaction() as conn:
        return await add_message(
            conn,
            conversation["id"],
            "bot",
            text,
            language=language,
            parts=[{"k": "say", "t": text}],
            outcome="chat",
            writer="phrase",
        )


# --- People --------------------------------------------------------------------------------------


async def somebody_there(app: Services, bot: Row) -> bool:
    """Is the inbox open in front of somebody, or are these the hours in which people answer?"""
    if app.hub.watchers(bot["workspace_id"]) > 0:
        return True
    hours = bot["contact"].get("hours")
    if not hours:
        return False
    offset = await app.db.fetchval("SELECT utc_offset_min FROM workspace WHERE id = $1", bot["workspace_id"])
    return in_hours(hours, datetime.now(UTC) + timedelta(minutes=offset))


def in_hours(hours: dict[str, Any], now: datetime) -> bool:
    """`{"days": [0, 1, 2, 3, 4], "from": "09:00", "to": "18:00"}` in the time of the workspace."""
    if now.weekday() not in hours.get("days", []):
        return False
    return bool(hours.get("from", "00:00") <= now.strftime("%H:%M") < hours.get("to", "24:00"))


async def call_person(
    conn: Conn, app: Services, bot: Row, conversation_id: UUID, language: str, *, name: str = "", email: str = ""
) -> dict[str, Any]:
    """The visitor wants a person. The conversation moves to the top of the inbox."""
    here = await somebody_there(app, bot)
    row = await conn.fetchrow(
        """UPDATE conversation SET status = CASE WHEN status = 'person' THEN status ELSE 'waiting' END,
                  waiting_since = coalesce(waiting_since, now()), unread = true,
                  visitor_name = CASE WHEN $2 <> '' THEN $2 ELSE visitor_name END,
                  visitor_email = CASE WHEN $3 <> '' THEN $3 ELSE visitor_email END
           WHERE id = $1 RETURNING *""",
        conversation_id, clean(name)[:120], email,
    )  # fmt: skip
    key = "person" if here or row["visitor_email"] else "person_away"
    text = lang.say(language, key, name=company_of(bot))
    message = await add_message(
        conn, conversation_id, "bot", text, language=language, parts=[{"k": "say", "t": text, "ask": "" if key == "person" else "email"}],
        outcome="handoff", writer="phrase",
    )  # fmt: skip
    await publish(conn, bot["workspace_id"], "conversation", id=conversation_id, status=row["status"])
    await publish(conn, conversation_id, "status", status=row["status"])
    await webhooks.emit(conn, bot["workspace_id"], "conversation.waiting", {
        "conversation": row["no"], "subject": row["subject"], "email": row["visitor_email"], "name": row["visitor_name"],
    })  # fmt: skip
    app.jobs.wake()
    return message


async def set_status(conn: Conn, row: Row, status: str, *, who: UUID | None, name: str) -> None:
    """Take over, give back to the bot, or close. Each leaves a line in the conversation."""
    if status == row["status"] and (status != "person" or row["assigned_to"] == who):
        return
    await conn.execute(
        """UPDATE conversation SET status = $2, assigned_to = CASE WHEN $2 = 'person' THEN $3 ELSE assigned_to END,
                  waiting_since = CASE WHEN $2 = 'waiting' THEN now() END, unread = false WHERE id = $1""",
        row["id"], status, who,
    )  # fmt: skip
    said = {
        "person": f"{name} joined the chat",
        "bot": f"{name} handed the chat back to the bot",
        "closed": f"{name} closed the chat",
    }
    if status in said:
        await add_message(conn, row["id"], "event", said[status], author_id=who, author_name=name)
    await publish(conn, row["workspace_id"], "conversation", id=row["id"], status=status)
    await publish(conn, row["id"], "status", status=status)


_EMAIL = re.compile(r"[^@\s]{1,64}@[^@\s]+\.[^@\s]{2,}")


def tidy_email(value: str) -> str:
    value = value.strip()
    if value and (len(value) > 254 or not _EMAIL.fullmatch(value)):
        raise Invalid("This does not look like an email address.")
    return value
