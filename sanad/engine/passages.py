"""Cut a document into passages, the units that search finds.

A passage is one thought: a paragraph or two, a list with the sentence that introduces it, a few rows of
a table. It never cuts a sentence, never crosses a headline, and knows the headlines above it, because
"It costs ₹500" says nothing without "Moving house".

Sentences are numbered through the whole source. Answers point to those numbers, and the viewer marks
them.
"""

from dataclasses import dataclass
from typing import Any

from sanad.engine.text import lexemes, sentences
from sanad.reading.document import Block, Document

TARGET_WORDS = 110
MAX_WORDS = 180
SHEET_WORDS = 70  # rows of a large table are found better in small groups


@dataclass
class StoredPage:
    """A page as the viewer needs it."""

    no: int
    title: str
    url: str | None
    width: float | None
    height: float | None
    image: str | None
    blocks: list[dict[str, Any]]
    marks: dict[str, list[tuple[int, ...]]] | None


@dataclass
class Passage:
    ord: int
    page_no: int
    heading: str
    # n: number, t: text, k: kind; for lists and tables o, g, c; j: goes on in the block of the last one
    sentences: list[dict[str, Any]]

    @property
    def text(self) -> str:
        return join_sentences(self.sentences)

    @property
    def search_text(self) -> str:
        return f"{self.heading}\n{self.text}" if self.heading else self.text


@dataclass
class Prepared:
    pages: list[StoredPage]
    passages: list[Passage]
    sentences: int
    words: int


def prepare(document: Document, *, kind: str = "") -> Prepared:
    pages: list[StoredPage] = []
    passages: list[Passage] = []
    number = 0
    path: list[tuple[int, str]] = []
    section: list[tuple[int, list[dict[str, Any]]]] = []  # page, sentences of one block

    def close() -> None:
        if section:
            names = [document.title, *(text for _, text in path)]
            passages.extend(
                _pack(section, _breadcrumb(names), len(passages), SHEET_WORDS if kind == "sheet" else TARGET_WORDS)
            )
            section.clear()

    for index, page in enumerate(document.pages, start=1):
        stored: list[dict[str, Any]] = []
        marks: dict[str, list[tuple[int, ...]]] = {}
        if page.url is not None or kind in ("sheet", "qa"):  # every page stands for itself
            close()
            path = [(0, page.title)] if page.title and page.title != document.title else []
        for block in page.blocks:
            spans = [(0, len(block.text))] if block.kind in ("tr", "h") else sentences(block.text)
            if not spans:
                continue
            numbered = []
            for start, end in spans:
                number += 1
                numbered.append((number, block.text[start:end]))
                if block.words:
                    marks[str(number)] = [
                        (max(a, start) - start, min(b, end) - start, x0, y0, x1, y1)
                        for a, b, x0, y0, x1, y1 in block.words
                        if a < end and b > start
                    ]
            stored.append(_stored(block, numbered))
            if block.kind == "h":
                close()
                while path and path[-1][0] >= block.level:
                    path.pop()
                path.append((block.level, block.text))
                continue
            section.append((index, [_sentence(block, n, t, first=n == numbered[0][0]) for n, t in numbered]))
        pages.append(
            StoredPage(index, page.title, page.url, page.width, page.height, page.image, stored, marks or None)
        )
    close()
    words = sum(len(s["t"].split()) for p in passages for s in p.sentences)
    return Prepared(pages, passages, number, words)


def _stored(block: Block, numbered: list[tuple[int, str]]) -> dict[str, Any]:
    out: dict[str, Any] = {"k": block.kind, "s": [list(item) for item in numbered]}
    if block.level:
        out["l"] = block.level
    if block.number:
        out["o"] = block.number
    if block.group:
        out["g"] = block.group
    if block.cells:
        out["c"] = [list(c) for c in block.cells]
    return out


def _sentence(block: Block, number: int, text: str, *, first: bool) -> dict[str, Any]:
    out: dict[str, Any] = {"n": number, "t": text, "k": block.kind}
    if not first:
        out["j"] = True
    if block.number:
        out["o"] = block.number
    if block.group:
        out["g"] = block.group
    if block.cells:
        out["c"] = [list(c) for c in block.cells]
    return out


def join_sentences(items: list[dict[str, Any]]) -> str:
    """The text that the models read: one line for each item of a list and each row of a table."""
    out = ""
    for s in items:
        if s.get("j") and out:
            out += " " + s["t"]
            continue
        mark = f"{s['o']} " if s.get("o") else "- " if s["k"] == "li" else ""
        out += ("\n" if s["k"] != "p" and out else " " if out else "") + mark + s["t"]
    return out


def _breadcrumb(names: list[str]) -> str:
    out: list[str] = []
    for name in names:
        name = name.strip()
        if (
            name
            and (not out or name.casefold() != out[-1].casefold())
            and name.casefold() not in (o.casefold() for o in out)
        ):
            out.append(name)
    return " › ".join(out)


def _count(items: list[dict[str, Any]]) -> int:
    return sum(len(s["t"].split()) for s in items)


def _pack(section: list[tuple[int, list[dict[str, Any]]]], heading: str, first: int, target: int) -> list[Passage]:
    """Fill passages with whole blocks; keep a list with its introduction."""
    units: list[tuple[int, list[dict[str, Any]]]] = []
    for page, items in section:
        previous = units[-1] if units else None
        joins = (
            previous is not None
            and items[0]["k"] in ("li", "tr")
            and (
                previous[1][-1].get("g") == items[0].get("g")
                or previous[1][-1]["t"].rstrip().endswith(":")
                or (items[0]["k"] == "tr" and previous[1][0]["k"] == "p" and _count(previous[1]) <= 30)
            )
        )
        if joins and previous is not None:
            previous[1].extend(items)
        else:
            units.append((page, list(items)))

    small: list[tuple[int, list[dict[str, Any]]]] = []
    for page, items in units:
        total = _count(items)
        if total <= (target if target < TARGET_WORDS else MAX_WORDS):
            small.append((page, items))
            continue
        # Too long for one passage: cut it into parts of equal size, between sentences, and repeat the
        # sentence that introduces a list.
        intro = [items[0]] if items[0]["k"] == "p" and len(items) > 1 and items[1]["k"] in ("li", "tr") else []
        rest = items[len(intro) :]
        share = _count(rest) / max(2, round(_count(rest) / target))
        part, taken, done = list(intro), 0.0, 0
        for item in rest:
            words = len(item["t"].split())
            if len(part) > len(intro) and taken + words / 2 > share * (done + 1):
                small.append((page, part))
                part, done = list(intro), done + 1
            part.append(item)
            taken += words
        small.append((page, part))

    out: list[Passage] = []
    for page, items in small:
        last = out[-1] if out else None
        fits = last is not None and _count(last.sentences) + _count(items) <= target
        table = items[0]["k"] == "tr" or (last is not None and last.sentences[-1]["k"] == "tr")
        if last is not None and fits and not table:
            last.sentences.extend(items)
        else:
            out.append(Passage(first + len(out), page, heading, items))
    return out


def search_lexemes(passage: Passage) -> list[str]:
    """The headline counts twice: it names the subject."""
    return [*lexemes(passage.heading), *lexemes(passage.search_text)]
