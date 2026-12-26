"""From a question to an answer that can be checked.

    question -> search -> does Sanad know it? -> no:  "I don't know", and the closest thing it found
                                              -> yes: Claude writes, each statement is checked
                                                      or, without Claude, the sources are quoted

An answer is a list of parts and a list of citations. A citation names the source, the page and the
sentences, so that the chat can open the document at the right place and mark them.
"""

import re
import time
from collections.abc import AsyncIterator, Sequence
from dataclasses import asdict, dataclass, field
from typing import Any
from uuid import UUID

import structlog

from sanad.core.db import Database
from sanad.engine import gate, lang, quotes
from sanad.engine.claude import Bill, Claude, ClaudeDown, Statement
from sanad.engine.models import Models, Span
from sanad.engine.search import Candidate, Found, search
from sanad.engine.text import lexemes, number_words, numbers, shorten

log = structlog.get_logger("answer")

PASSAGES_FOR_CLAUDE = 7
CLOSEST_FROM = -4.5  # a source that is further away is not worth a mention
GLUE_WORDS = 12


@dataclass(frozen=True)
class Asker:
    """The bot, as far as the engine needs to know it."""

    bot_id: UUID
    company: str
    strictness: str = "balanced"
    instructions: str = ""
    visitor: bool = True  # visitors do not see the titles of closed sources


@dataclass
class Step:
    name: str  # search, read, write
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass
class Part:
    """One part of the answer, ready to be shown, with the citations it brings along."""

    part: dict[str, Any]
    citations: list[dict[str, Any]]


@dataclass
class Answer:
    language: str
    outcome: str = "unknown"  # answered, partly, unknown, disagree, chat, handoff
    writer: str = "phrase"
    parts: list[dict[str, Any]] = field(default_factory=list)
    citations: list[dict[str, Any]] = field(default_factory=list)
    trace: dict[str, Any] = field(default_factory=dict)
    ms: int = 0
    bill: Bill = field(default_factory=Bill)
    vector: Any = None  # of the question, to group the ones without an answer
    closest: dict[str, Any] | None = None

    @property
    def text(self) -> str:
        return plain_text(self.parts)


def plain_text(parts: Sequence[dict[str, Any]]) -> str:
    out: list[str] = []
    for p in parts:
        if p["k"] == "list":
            out += [p["intro"]] if p.get("intro") else []
            out += [f"{i['o'] or '•'} {i['t']}" for i in p["items"]]
        elif p["k"] == "table":
            out += ["; ".join(f"{name}: {value}" for name, value in row) for row in p["rows"]]
        elif p["k"] == "text" and out and not p.get("new"):
            out[-1] += p["t"]
        else:
            out.append(p["t"])
    return "\n".join(line.strip() for line in out if line.strip())


Event = Step | Part | Answer


async def answer(
    db: Database,
    models: Models,
    claude: Claude | None,
    asker: Asker,
    question: str,
    *,
    history: Sequence[tuple[str, str]] = (),
    default_language: str = "en",
) -> AsyncIterator[Event]:
    """Yields steps while it works, parts as soon as they are certain, and the whole answer at the end."""
    began = time.perf_counter()
    language = lang.detect(question, default_language)
    result = Answer(language)

    kind = lang.small_talk(question)
    if kind is not None:
        result.outcome = "chat"
        yield _say(result, lang.say(language, kind, name=asker.company))
        yield _finish(result, began)
        return
    if lang.wants_person(question):
        result.outcome = "handoff"  # the chat says who comes, and when
        yield _finish(result, began)
        return

    yield Step("search")
    before = next((text for who, text in reversed(history) if who == "visitor"), "")
    quoting = claude is None or not claude.on  # Claude translates, a quote does not
    found, verdict = await _look(db, models, asker, question, language, "", quoting=quoting)
    if not verdict.known and before:
        # "And for Nest 200?" only makes sense together with the question before it.
        again = await _look(db, models, asker, question, language, before, quoting=quoting)
        if again[1].chance > verdict.chance + 0.1:
            found, verdict = again
    result.vector = found.vector
    result.trace = _trace(found, verdict)
    sources = await db.fetchval("SELECT count(*) FROM source WHERE bot_id = $1 AND version > 0", asker.bot_id)
    yield Step("read", {"sources": sources, "passages": len(found.judged)})

    hopeless = verdict.chance < gate.HOPELESS
    if claude is not None and claude.on and found.judged and not hopeless:
        yield Step("write")
        try:
            async for part in _with_claude(claude, asker, question, language, found, history, result):
                yield part
        except ClaudeDown as exc:
            result.trace["claude"] = str(exc)
        if result.parts:
            async for part in _add_conflicts(db, asker, found, result):
                yield part
            yield _finish(result, began)
            return
        if "claude" not in result.trace:  # it answered: NO_ANSWER, or nothing that could be proved
            verdict = gate.Verdict(False, verdict.chance, verdict.needed, verdict.signals)
            result.trace["gate"]["known"] = False
            result.trace["gate"]["by"] = "claude"
            result.writer = "claude"

    if verdict.known:
        async for part in _with_quotes(db, models, asker, question, language, found, result):
            yield part
    if not result.parts:
        for part in _unknown(asker, language, found, sources, result):
            yield part
    yield _finish(result, began)


async def _look(
    db: Database, models: Models, asker: Asker, question: str, language: str, before: str, *, quoting: bool
) -> tuple[Found, gate.Verdict]:
    found = await search(db, models, asker.bot_id, question, language, before, quoting=quoting)
    return found, await weigh(models, found, f"{before} {question}".strip(), asker.strictness)


async def weigh(models: Models, found: Found, question: str, strictness: str) -> gate.Verdict:
    """Collect the signals for the best passage, or for one that is nearly as good and clearer."""
    english = found.language == "en"
    top = [c for c in found.judged[:3] if (c.score or -20.0) > found.best - 1.0]
    if not top:
        return gate.decide(gate.Signals(-20.0, None, english=english), strictness)
    spans: list[Span] = []
    if english:
        clock = time.perf_counter()
        spans = await models.read(question, [c.text for c in top])
        found.ms["reader"] = round((time.perf_counter() - clock) * 1000)
    choices = []
    for index, c in enumerate(top):
        reader = spans[index].margin if spans and not _in_table(c, spans[index]) else None
        odd = gate.stranger(question, f"{c.heading} {c.text}")
        choices.append(gate.decide(gate.Signals(c.score or -20.0, reader, odd, english), strictness))
    return max(choices, key=lambda v: v.chance)


def _in_table(candidate: Candidate, span: Span) -> bool:
    rows = sum(1 for s in candidate.sentences if s["k"] == "tr")
    return rows > 0 and (
        rows == len(candidate.sentences) or "; " in candidate.text[max(0, span.start - 60) : span.end + 60]
    )


# --- Without Claude: quotes ----------------------------------------------------------------------


async def _with_quotes(
    db: Database, models: Models, asker: Asker, question: str, language: str, found: Found, result: Answer
) -> AsyncIterator[Part]:
    top = [c for c in found.judged if (c.score or -20.0) > found.best - 2.0][:3]
    clock = time.perf_counter()
    units = await quotes.score_units(models, found.question, top)
    floor = 0.0 if language == "en" else -1.5
    chosen = quotes.choose(units, floor, spread=1.8 if language == "en" else 4.0)
    result.trace["ms"]["sentences"] = round((time.perf_counter() - clock) * 1000)
    result.trace["sentences"] = [
        {"n": u.sentences[0]["n"], "src": u.candidate.source_no, "score": round(u.score, 2), "t": shorten(u.text, 160)}
        for u in sorted(units, key=lambda u: -u.score)[:8]
    ]
    result.writer = "quote"
    conflict = await _conflict_of(db, asker, [(q.candidate.source_no, n) for q in chosen for n in q.numbers])
    if conflict is not None:
        result.outcome = "disagree"
        yield _say(result, lang.say(language, "disagree"))
        for side in ("a", "b"):
            shown = await _side(db, asker, conflict, side)
            if shown is not None:
                yield _show(result, shown[0], [shown[1]])
        return
    result.outcome = "answered"
    for index, quote in enumerate(chosen):
        citation = _cite(quote.candidate, quote.sentences, asker)
        part = _part_of(quote)
        if language == "en":
            await _mark_exact(models, question, quote, part, citation)
        key = "team" if quote.candidate.kind == "qa" else "quote" if index == 0 else "quote_more"
        yield _say(result, lang.say(language, key, title=citation["title"], name=asker.company), lead=True)
        yield _show(result, part, [citation])


def _part_of(quote: quotes.Quote) -> dict[str, Any]:
    if quote.shape == "table":
        return {"k": "table", "rows": [i["c"] for i in quote.items], "hits": quote.hits}
    if quote.shape == "list":
        return {"k": "list", "intro": quote.intro, "items": quote.items, "hits": quote.hits}
    return {"k": "quote", "t": quote.text}


async def _mark_exact(
    models: Models, question: str, quote: quotes.Quote, part: dict[str, Any], citation: dict[str, Any]
) -> None:
    """Find the exact words ("7 working days") in the quote, for bold print and for the page of the PDF."""
    if quote.shape == "list":
        return
    text = quote.text
    span = (await models.read(question, [text]))[0]
    if span.margin < -4 or span.end <= span.start or span.end - span.start > 90:
        return
    at = 0
    for index, s in enumerate(quote.sentences):
        end = at + len(s["t"])
        if at <= span.start < end:
            inside = (span.start - at, min(span.end, end) - at)
            citation["w"] = [s["n"], *inside]
            if quote.shape == "p":
                part["b"] = [span.start, min(span.end, end)]
            else:
                cell = _cell_at(s, inside[0])
                if cell is not None:
                    part["exact"] = [index, cell]
            return
        at = end + 1


def _cell_at(sentence: dict[str, Any], offset: int) -> int | None:
    """Which cell of the row "Plan: Nest 100; Price: ₹699" holds the character at `offset`."""
    at = 0
    for index, (name, value) in enumerate(sentence.get("c", [])):
        length = len(value) + (len(name) + 2 if name else 0)
        if at <= offset < at + length:
            return index if index > 0 else None
        at += length + 2
    return None


# --- With Claude ---------------------------------------------------------------------------------


async def _with_claude(
    claude: Claude,
    asker: Asker,
    question: str,
    language: str,
    found: Found,
    history: Sequence[tuple[str, str]],
    result: Answer,
) -> AsyncIterator[Part]:
    top = [c for c in found.judged if (c.score or -20.0) > found.best - 6.0][:PASSAGES_FOR_CLAUDE]
    checks: list[dict[str, Any]] = []
    result.trace["checks"] = checks
    result.writer = "claude"
    waiting = ""  # words between two statements, shown only together with the next proved one
    missing = ""
    clock = time.perf_counter()
    statements = claude.write(
        question, language, top, instructions=asker.instructions, history=history, bill=result.bill
    )  # fmt: skip
    async for statement in statements:
        text = statement.text
        head, mark, tail = text.partition("MISSING:")
        if missing or mark:
            missing += tail if mark else text
            text = head if mark else ""
        if not text.strip():
            waiting += text
            continue
        if not statement.places:
            fine = len(text.split()) <= GLUE_WORDS and not numbers(text)
            checks.append({"t": shorten(text.strip(), 200), "ok": fine, "why": "" if fine else "no source"})
            waiting += text if fine else ""
            continue
        wrong = unproved_numbers(statement, top, question)
        checks.append(
            {
                "t": shorten(text.strip(), 200),
                "ok": not wrong,
                "why": f"not in the source: {', '.join(wrong)}" if wrong else "",
            }
        )
        if wrong:
            log.info("statement_held_back", bot=str(asker.bot_id))
            continue
        citations = _citations_of(statement, top, asker)
        yield _show(result, {"k": "text", "t": waiting + text}, citations)
        waiting = ""
    result.trace["ms"]["claude"] = round((time.perf_counter() - clock) * 1000)
    if result.parts:
        result.outcome = "partly" if missing.strip() else "answered"
        if missing.strip():
            yield _show(result, {"k": "missing", "t": missing.strip(), "new": True}, [])


def unproved_numbers(statement: Statement, candidates: Sequence[Candidate], question: str) -> list[str]:
    """The numbers of a statement that its own sentences do not contain."""
    said = numbers(statement.text)
    if not said:
        return []
    texts = [question]
    for index, position in statement.places:
        if index < len(candidates):
            candidate = candidates[index]
            texts.append(candidate.heading)
            if position < len(candidate.sentences):
                texts.append(candidate.sentences[position]["t"])
    proof = " ".join(texts)
    allowed = numbers(proof) | number_words(proof)
    # 18:00 may be written as 6 pm.
    allowed |= {str(int(n) - 12) for n in allowed if n.isdigit() and 13 <= int(n) <= 24}
    # The numbers of a list ("1. ... 2. ...") are not facts.
    items = set(re.findall(r"(?:^|\n)\s*(\d{1,2})[.)]\s", statement.text))
    return sorted(said - allowed - items)


def _citations_of(statement: Statement, candidates: Sequence[Candidate], asker: Asker) -> list[dict[str, Any]]:
    out = []
    places = sorted({p for p in statement.places if p[0] < len(candidates)})
    for index in dict.fromkeys(i for i, _ in places):
        candidate = candidates[index]
        sentences = [candidate.sentences[at] for i, at in places if i == index and at < len(candidate.sentences)]
        if sentences:
            out.append(_cite(candidate, sentences, asker))
    return out


# --- Shared --------------------------------------------------------------------------------------


def _unknown(asker: Asker, language: str, found: Found, sources: int, result: Answer) -> list[Part]:
    result.outcome = "unknown"
    key = "unknown_none" if sources == 0 else "unknown_one" if sources == 1 else "unknown"
    out = [_say(result, lang.say(language, key, count=sources))]
    best = found.judged[0] if found.judged else None
    if best is not None and (best.score or -20.0) > CLOSEST_FROM:
        result.closest = _cite(best, best.sentences[:2], asker)
        if best.open or not asker.visitor:
            out.append(_show(result, {"k": "closest", "t": lang.say(language, "closest")}, [result.closest]))
    return out


async def _conflict_of(db: Database, asker: Asker, used: Sequence[tuple[int, int]]) -> Any:
    if not used:
        return None
    return await db.fetchrow(
        """SELECT c.* FROM conflict c JOIN unnest($2::int[], $3::int[]) AS u (source, sentence)
             ON (c.a_source, c.a_sentence) = (u.source, u.sentence) OR (c.b_source, c.b_sentence) = (u.source, u.sentence)
           WHERE c.bot_id = $1 AND c.status = 'open' ORDER BY c.created_at LIMIT 1""",
        asker.bot_id, [s for s, _ in used], [n for _, n in used],
    )  # fmt: skip


async def _side(db: Database, asker: Asker, conflict: Any, side: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """One of the two sentences that contradict each other, as a quote."""
    row = await db.fetchrow(
        """SELECT p.id, p.page_no, p.heading, p.sentences, p.text, s.no AS source_no, s.title, s.kind, s.open_to_visitors, g.url,
                  g.title AS page_title
           FROM passage p JOIN source s ON s.id = p.source_id LEFT JOIN source_page g ON g.source_id = s.id AND g.no = p.page_no
           WHERE p.bot_id = $1 AND p.live AND s.no = $2
             AND EXISTS (SELECT 1 FROM jsonb_array_elements(p.sentences) x WHERE (x ->> 'n')::int = $3) LIMIT 1""",
        asker.bot_id, conflict[f"{side}_source"], conflict[f"{side}_sentence"],
    )  # fmt: skip
    if row is None:
        return None
    sentence = next(s for s in row["sentences"] if s["n"] == conflict[f"{side}_sentence"])
    candidate = Candidate(
        str(row["id"]), row["source_no"], row["title"], row["kind"], row["page_no"], row["heading"], row["sentences"], row["text"],
        open=row["open_to_visitors"], url=row["url"], page_title=row["page_title"] or "",
    )  # fmt: skip
    citation = _cite(candidate, [sentence], asker)
    value = conflict[f"{side}_value"].split(",")[0]
    at = sentence["t"].lower().find(value.lower())
    part: dict[str, Any] = {"k": "quote", "t": sentence["t"], "side": side}
    if at >= 0 and value:
        part["b"] = [at, at + len(value)]
        citation["w"] = [sentence["n"], at, at + len(value)]
    return part, citation


async def _add_conflicts(db: Database, asker: Asker, found: Found, result: Answer) -> AsyncIterator[Part]:
    """Claude used a sentence that another source contradicts, and did not say so: show the other side."""
    used = [(c["src"], n) for c in result.citations for n in c["s"]]
    conflict = await _conflict_of(db, asker, used)
    if conflict is None:
        return
    result.outcome = "disagree"
    sides = {s: (conflict[f"{s}_source"], conflict[f"{s}_sentence"]) for s in ("a", "b")}
    unsaid = [s for s, place in sides.items() if place not in used]
    if unsaid:
        shown = await _side(db, asker, conflict, unsaid[0])
        if shown is not None:
            yield _say(result, lang.say(result.language, "disagree"))
            yield _show(result, shown[0], [shown[1]])


def _cite(candidate: Candidate, sentences: Sequence[dict[str, Any]], asker: Asker) -> dict[str, Any]:
    """What the chat needs to open the source at the right place."""
    title = candidate.page_title if candidate.kind in ("site", "qa") and candidate.page_title else candidate.title
    trail = candidate.heading.split(" › ")[1:]
    if trail and trail[0] == title:
        trail = trail[1:]
    out: dict[str, Any] = {
        "src": candidate.source_no, "title": title, "kind": candidate.kind, "page": candidate.page_no,
        "heading": " › ".join(trail), "quote": shorten(" ".join(s["t"] for s in sentences), 400),
        "s": [s["n"] for s in sentences], "open": candidate.open,
    }  # fmt: skip
    if candidate.url:
        out["url"] = candidate.url
    if asker.visitor and not candidate.open:
        out |= {"title": "", "heading": "", "page": 0}
        out.pop("url", None)
    return out


def _say(result: Answer, text: str, *, lead: bool = False) -> Part:
    return _show(result, {"k": "lead" if lead else "say", "t": text}, [])


def _show(result: Answer, part: dict[str, Any], citations: Sequence[dict[str, Any]]) -> Part:
    """Add a part. The same place is cited once, however often it is used."""
    numbers_, fresh = [], []
    for c in citations:
        key = (c["src"], c["page"], c["s"])
        index = next((i for i, k in enumerate(result.citations) if (k["src"], k["page"], k["s"]) == key), None)
        if index is None:
            index = len(result.citations)
            result.citations.append(c)
            fresh.append(c)
        if index not in numbers_:
            numbers_.append(index)
    if numbers_:
        part = {**part, "c": numbers_}
    result.parts.append(part)
    return Part(part, fresh)


def _trace(found: Found, verdict: gate.Verdict) -> dict[str, Any]:
    return {
        "question": found.question, "language": found.language, "missing": found.missing, "ms": dict(found.ms),
        "gate": verdict.as_json(),
        "candidates": [
            {
                "src": c.source_no, "title": c.title, "page": c.page_no, "heading": c.heading.partition(" › ")[2],
                "text": shorten(c.text, 420), "meaning": c.by_meaning, "words": c.by_words, "matched": c.matched[:12],
                "fused": round(c.fused, 5), "score": c.score,
            }
            for c in found.candidates[:14]
        ],
    }  # fmt: skip


def _finish(result: Answer, began: float) -> Answer:
    result.ms = round((time.perf_counter() - began) * 1000)
    if result.bill.model:
        result.trace["model"] = asdict(result.bill)
    return result


def same_words(a: str, b: str) -> float:
    """How much two short texts overlap, from 0 to 1."""
    x, y = set(lexemes(a)), set(lexemes(b))
    return len(x & y) / len(x | y) if x | y else 0.0
