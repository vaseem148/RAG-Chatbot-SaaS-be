"""Find places where two sources say different things about the same matter.

"A late fee of ₹50 is added" on the website and "a late fee of ₹100 is added" in the terms: a chatbot
that picks one of them is wrong half of the time. Sanad compares every sentence that holds an amount, a
speed or a time with the sentences of the other sources that mean nearly the same, and reports pairs
where the unit is the same and the number is not.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import numpy as np

from sanad.core.db import Conn
from sanad.core.events import publish
from sanad.engine.text import lexemes, number_words, numbers, plain_digits
from sanad.services import Services

# Measured on all pairs of the demo documents: the real contradictions are at 0.93 and above, share most of
# their words, and the judge calls each sentence a good answer to the other one (3.6 and above).
SIMILAR = 0.92
SHARED_WORDS = 0.7
LEAST_WORDS = 4
JUDGED = 3.0
NEIGHBOURS = 6
MOST_SENTENCES = 1_500  # of one source; a longer one is compared in part

_NUMBER = r"\d[\d,]*(?:\.\d+)?"
_UNITS: list[tuple[str, re.Pattern[str]]] = [
    (
        "money",
        re.compile(
            rf"(?:₹|rs\.?|inr|usd|\$|€|£|ரூ\.?)\s?({_NUMBER})|({_NUMBER})\s?(?:rupees|dollars|euros?|ரூபாய்)", re.I
        ),
    ),
    ("percent", re.compile(rf"({_NUMBER})\s?(?:%|percent|per cent)", re.I)),
    ("speed", re.compile(rf"({_NUMBER})\s?(?:mbps|mbit/s)", re.I)),
    ("data", re.compile(rf"({_NUMBER})\s?(?:gb|tb|mb)\b", re.I)),
    ("minutes", re.compile(rf"\b({_NUMBER}|[a-z]+)[ -](?:minutes?|mins?)\b", re.I)),
    ("hours", re.compile(rf"\b({_NUMBER}|[a-z]+)[ -](?:hours?|hrs?)\b", re.I)),
    ("days", re.compile(rf"\b({_NUMBER}|[a-z]+)[ -](?:(?:working|business|calendar) )?days?\b", re.I)),
    ("weeks", re.compile(rf"\b({_NUMBER}|[a-z]+)[ -]weeks?\b", re.I)),
    ("months", re.compile(rf"\b({_NUMBER}|[a-z]+)[ -]months?\b", re.I)),
    ("years", re.compile(rf"\b({_NUMBER}|[a-z]+)[ -]years?\b", re.I)),
    ("kilometres", re.compile(rf"({_NUMBER})\s?(?:km|kilomet(?:er|re)s?)\b", re.I)),
]
_ADDRESS = re.compile(r"[\w.+-]+@[\w.-]+\w|\+?\d[\d ]{7,}\d")
_NAME = re.compile(r"(?<![.!?:;] )(?<!^)\b[A-Z][\w-]+(?: \d+)?")


@dataclass(frozen=True)
class Statement:
    source: int
    page: int
    number: int
    text: str
    heading: str
    kind: str
    facts: dict[str, frozenset[str]]


@dataclass(frozen=True)
class Pair:
    a: Statement
    b: Statement
    unit: str
    similarity: float


def facts(text: str) -> dict[str, frozenset[str]]:
    """`A late fee of ₹50 after 10 days` -> {money: {50}, days: {10}}."""
    text = plain_digits(text)
    out: dict[str, set[str]] = {}
    for unit, pattern in _UNITS:
        for match in pattern.finditer(text):
            said = next(g for g in match.groups() if g)
            value = numbers(said) or number_words(said)
            if value:
                out.setdefault(unit, set()).update(value)
    return {unit: frozenset(values) for unit, values in out.items()}


def statements(rows: Sequence[Any]) -> list[Statement]:
    out, seen = [], set()
    for row in rows:
        muted = set(row["muted"])
        for s in row["sentences"]:
            key = (row["no"], s["n"])
            if s["n"] in muted or key in seen or s["k"] == "tr":  # rows of tables need their column names
                continue
            seen.add(key)
            found = facts(s["t"])
            if found:
                out.append(Statement(row["no"], row["page_no"], s["n"], s["t"], row["heading"], s["k"], found))
    return out


def disagree(a: Statement, b: Statement, similarity: float) -> Pair | None:
    if similarity < SIMILAR:
        return None
    words_a, words_b = (_subject(s.text) for s in (a, b))
    fewer = min(len(words_a), len(words_b))
    if fewer < LEAST_WORDS or len(words_a & words_b) / fewer < SHARED_WORDS:
        return None
    if set(_ADDRESS.findall(a.text)) != set(_ADDRESS.findall(b.text)):  # two offices with their own rules
        return None
    # "Nest 100 costs ..." and "Nest 200 costs ..." speak about different things.
    names_a, names_b = (set(_NAME.findall(s.text)) for s in (a, b))
    if names_a and names_b and not names_a & names_b:
        return None
    for unit in a.facts.keys() & b.facts.keys():
        if not a.facts[unit] & b.facts[unit]:
            others = [u for u in a.facts.keys() & b.facts.keys() if u != unit and a.facts[u] & b.facts[u]]
            # Every other number that both have in common must be the same: it is part of the subject.
            if len(others) == len((a.facts.keys() & b.facts.keys()) - {unit}):
                return Pair(a, b, unit, similarity)
    return None


def _subject(text: str) -> set[str]:
    return {w for w in lexemes(text) if not w[0].isdigit()}


async def look_for(app: Services, bot_id: UUID, source_no: int) -> int:
    """Compare a source that was just read with all others of the bot. Returns the number of open pairs."""
    rows = await app.db.fetch(
        """SELECT s.no, s.muted, p.id, p.source_id, p.page_no, p.heading, p.sentences, p.embedding
           FROM passage p JOIN source s ON s.id = p.source_id WHERE p.bot_id = $1 AND p.live AND s.no = $2 ORDER BY p.ord""",
        bot_id, source_no,
    )  # fmt: skip
    own = statements(rows)[:MOST_SENTENCES]
    pairs: dict[tuple[int, int, int, int], Pair] = {}
    if own:
        wanted = {(s.page, s.heading) for s in own}
        near = [r for r in rows if (r["page_no"], r["heading"]) in wanted]
        others: dict[Any, Any] = {}
        for row in near:
            for hit in await app.db.fetch(
                """WITH own AS MATERIALIZED (SELECT id, source_id, page_no, heading, sentences, embedding FROM passage
                                             WHERE bot_id = $1 AND live AND source_id <> $2)
                   SELECT own.id, s.no, s.muted, own.page_no, own.heading, own.sentences FROM own JOIN source s ON s.id = own.source_id
                   ORDER BY own.embedding <=> $3 LIMIT $4""",
                bot_id, row["source_id"], row["embedding"], NEIGHBOURS,
            ):  # fmt: skip
                others[hit["id"]] = hit
        theirs = statements(list(others.values()))
        units = {u for s in own for u in s.facts}
        theirs = [s for s in theirs if units & s.facts.keys()]
        if theirs:
            mine = await app.models.embed_passages([s.text for s in own])
            them = await app.models.embed_passages([s.text for s in theirs])
            likeness = mine @ them.T
            for i, j in zip(*np.where(likeness >= SIMILAR), strict=True):
                pair = disagree(own[i], theirs[j], float(likeness[i, j]))
                if pair is not None and await _same_matter(app, pair):
                    a, b = sorted((pair.a, pair.b), key=lambda s: (s.source, s.number))
                    pairs[(a.source, a.number, b.source, b.number)] = Pair(a, b, pair.unit, pair.similarity)
    async with app.db.transaction() as conn:
        return await _store(conn, bot_id, source_no, pairs)


async def _same_matter(app: Services, pair: Pair) -> bool:
    there = await app.models.judge(pair.a.text, [pair.b.text])
    back = await app.models.judge(pair.b.text, [pair.a.text])
    return min(there[0], back[0]) >= JUDGED


async def _store(conn: Conn, bot_id: UUID, source_no: int, pairs: dict[tuple[int, int, int, int], Pair]) -> int:
    workspace_id = await conn.fetchval("SELECT workspace_id FROM bot WHERE id = $1", bot_id)
    await conn.execute(
        "DELETE FROM conflict WHERE bot_id = $1 AND (a_source = $2 OR b_source = $2) AND status = 'open'",
        bot_id,
        source_no,
    )
    # What the owner has already judged stays judged, as long as the words are the same.
    judged = {
        (r["a_quote"], r["b_quote"])
        for r in await conn.fetch(
            "SELECT a_quote, b_quote FROM conflict WHERE bot_id = $1 AND (a_source = $2 OR b_source = $2)",
            bot_id,
            source_no,
        )
    }
    fresh = [p for p in pairs.values() if (p.a.text, p.b.text) not in judged]
    for pair in fresh:
        a, b = pair.a, pair.b
        await conn.execute(
            """INSERT INTO conflict (workspace_id, bot_id, a_source, a_sentence, a_page, a_quote, a_value,
                                     b_source, b_sentence, b_page, b_quote, b_value)
               VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12)
               ON CONFLICT (bot_id, a_source, a_sentence, b_source, b_sentence) DO UPDATE SET
                 a_page = $5, a_quote = $6, a_value = $7, b_page = $10, b_quote = $11, b_value = $12,
                 status = 'open', outdated = NULL, settled_by = NULL, settled_at = NULL, created_at = now()""",
            workspace_id, bot_id, a.source, a.number, a.page, a.text, shown(a, pair.unit),
            b.source, b.number, b.page, b.text, shown(b, pair.unit),
        )  # fmt: skip
    if fresh:
        await publish(conn, workspace_id, "conflicts", bot=bot_id, open=len(fresh))
    return len(fresh)


def shown(statement: Statement, unit: str) -> str:
    """The number as the source writes it: ₹50, 10 Mbps."""
    pattern = next(p for u, p in _UNITS if u == unit)
    found = [m.group().strip() for m in pattern.finditer(plain_digits(statement.text))]
    return ", ".join(dict.fromkeys(found))[:80]
