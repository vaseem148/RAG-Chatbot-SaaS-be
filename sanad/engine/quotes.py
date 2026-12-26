"""Pick the sentences of a passage that answer the question, and show them as they stand in the source.

Without a language model Sanad does not write: it quotes. A good quote is short, complete and shaped like
the original. A step of a list comes with the whole list, a row of a table keeps the names of its columns,
and a sentence that begins with "It" brings the sentence before it.
"""

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sanad.engine.models import Models
from sanad.engine.search import Candidate
from sanad.engine.text import lexemes

MOST_UNITS = 26
MOST_WORDS = 55  # of a quote from running text
WHOLE_LIST = 7
ROWS_TOGETHER = 0.9  # rows of a table whose scores are this close are shown together
LINKED = re.compile(
    r"^(?:it|its|they|their|them|this|that|these|those|he|she|then|after that|afterwards|otherwise|also|but|and|so|you then|"
    r"if (?:you do|it|they|not)|in (?:this|that) (?:case|time)|there|we then|for (?:it|them|this|that)|the (?:same|money))\b",
    re.IGNORECASE,
)


@dataclass
class Unit:
    """A sentence, an item of a list or a row of a table."""

    candidate: Candidate
    at: int  # position of its first sentence in the candidate
    sentences: list[dict[str, Any]]
    score: float = -20.0

    @property
    def kind(self) -> str:
        return str(self.sentences[0]["k"])

    @property
    def text(self) -> str:
        return " ".join(s["t"] for s in self.sentences)


@dataclass
class Quote:
    candidate: Candidate
    sentences: list[dict[str, Any]]
    shape: str  # p, list, table
    score: float
    intro: str = ""
    items: list[dict[str, Any]] = field(default_factory=list)
    hits: list[int] = field(default_factory=list)  # which items or rows answer best

    @property
    def text(self) -> str:
        return " ".join(s["t"] for s in self.sentences)

    @property
    def numbers(self) -> list[int]:
        return [s["n"] for s in self.sentences]


def units_of(candidate: Candidate) -> list[Unit]:
    out: list[Unit] = []
    for at, s in enumerate(candidate.sentences):
        if s.get("j") and s["k"] == "li" and out:
            out[-1].sentences.append(s)
        else:
            out.append(Unit(candidate, at, [s]))
    return out


async def score_units(models: Models, question: str, candidates: Sequence[Candidate]) -> list[Unit]:
    """Judge every sentence of the best passages, with the headline above it."""
    units = [u for c in candidates for u in units_of(c)][:MOST_UNITS]
    scores = await models.judge(question, [f"{u.candidate.heading}\n{u.text}" for u in units])
    for unit, score in zip(units, scores, strict=True):
        unit.score = score
    return units


def choose(units: Sequence[Unit], floor: float, spread: float = 1.8) -> list[Quote]:
    """The best quote, and a second one from another place when it adds something.

    `spread`: how far below the best sentence its neighbours may be. It is wider when the judge is less sure
    about single sentences, that is when question and document are in different languages."""
    if not units:
        return []
    ranked = sorted(units, key=lambda u: (-u.score, u.candidate.source_no, u.at))
    first = _around(ranked[0], units, spread)
    quotes = [first]
    said = set(lexemes(first.text))
    for unit in ranked[1:]:
        other = unit.candidate
        if other is first.candidate or (other.source_no, other.page_no, other.heading) == (
            first.candidate.source_no, first.candidate.page_no, first.candidate.heading,
        ):  # fmt: skip
            continue
        if unit.score < max(ranked[0].score - 0.8, floor):
            break
        quote = _around(unit, units, spread)
        new = set(lexemes(quote.text)) - said
        if len(new) >= 3 and quote.shape != "table":
            quotes.append(quote)
            break
    return quotes


def _around(best: Unit, units: Sequence[Unit], spread: float) -> Quote:
    mine = [u for u in units if u.candidate is best.candidate]
    if best.candidate.kind == "qa" and all(u.kind == "p" for u in mine):  # somebody wrote it as an answer
        return Quote(best.candidate, [s for u in mine for s in u.sentences], "p", best.score)
    if best.kind == "tr":
        return _rows(best, units)
    if best.kind == "li":
        return _list(best, mine)
    index = first = mine.index(best)
    after = index + 1

    def words() -> int:
        return sum(len(u.text.split()) for u in mine[first:after])

    def joins(u: Unit) -> bool:
        return u.kind == "p" and words() + len(u.text.split()) <= MOST_WORDS

    # Go back while the sentence leans on the one before it.
    while first > 0 and joins(mine[first - 1]) and (
        LINKED.match(mine[first].text) or mine[first - 1].score > best.score - spread
    ):  # fmt: skip
        first -= 1
    while after < len(mine) and joins(mine[after]) and (
        mine[after].score > best.score - spread or (LINKED.match(mine[after].text) and mine[after].score > best.score - 2 * spread)
    ):  # fmt: skip
        after += 1
    chosen = mine[first:after]
    if after < len(mine) and mine[after].kind == "li" and chosen[-1].text.rstrip().endswith(":"):
        return _list(mine[after], mine)
    return Quote(best.candidate, [s for u in chosen for s in u.sentences], "p", best.score)


def _list(best: Unit, mine: Sequence[Unit]) -> Quote:
    group = best.sentences[0].get("g")
    items = [u for u in mine if u.kind == "li" and u.sentences[0].get("g") == group]
    start = mine.index(items[0])
    intro = mine[start - 1] if start > 0 and mine[start - 1].kind == "p" else None
    others = [u.score for u in items if u is not best]
    ordered = bool(best.sentences[0].get("o"))
    # One item of a long list is enough when it stands out; steps always belong together.
    if not ordered and len(items) > WHOLE_LIST and best.score - max(others) > 1.5:
        items = [best]
        intro = None
    items = items[:12]
    lead = intro if intro is not None and len(intro.text) <= 240 else None
    sentences = [*(lead.sentences if lead else []), *(s for u in items for s in u.sentences)]
    top = max(u.score for u in items)
    return Quote(
        best.candidate, sentences, "list", best.score, intro=lead.text if lead else "",
        items=[{"o": str(u.sentences[0].get("o", "")), "t": u.text} for u in items],
        hits=[i for i, u in enumerate(items) if u.score > top - 0.7] if len(items) > 1 and not ordered else [],
    )  # fmt: skip


def _rows(best: Unit, units: Sequence[Unit]) -> Quote:
    """The best row, and the rows of the same table that are about as good (three towns with one name)."""
    head = [c[0] for c in best.sentences[0].get("c", [])]
    rows = [
        u for u in units
        if u.kind == "tr" and u.candidate.source_no == best.candidate.source_no and u.candidate.page_no == best.candidate.page_no
        and u.score > best.score - ROWS_TOGETHER and _same_table(u, best, head)
    ]  # fmt: skip
    rows = sorted(sorted(rows, key=lambda u: -u.score)[:6], key=lambda u: u.sentences[0]["n"])
    return Quote(
        best.candidate, [u.sentences[0] for u in rows], "table", best.score,
        items=[{"c": u.sentences[0].get("c", [])} for u in rows], hits=[rows.index(best)] if best in rows else [],
    )  # fmt: skip


def _same_table(unit: Unit, best: Unit, head: list[str]) -> bool:
    if unit.candidate.kind == "sheet":
        return True
    return unit.sentences[0].get("g") == best.sentences[0].get("g") and bool(head)
