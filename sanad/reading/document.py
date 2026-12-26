"""What every reader produces, whatever the file was: pages with blocks of text.

A PDF also brings the place of every word on its page, so that a sentence can be marked exactly where
it stands. Other formats have no fixed pages; their viewer shows the blocks themselves.
"""

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

BlockKind = Literal["h", "p", "li", "tr"]
Word = tuple[int, int, int, int, int, int]  # start, end in the text; x0, y0, x1, y1 in 1/10000 of the page


class CannotRead(Exception):
    """The reason is shown to the person who added the source."""


@dataclass
class Block:
    kind: BlockKind
    text: str
    level: int = 0  # of a heading (1 is the highest) or of a list
    number: str = ""  # "3." in front of an item of a numbered list
    group: int = 0  # blocks of the same list or table share a number
    cells: list[tuple[str, str]] = field(default_factory=list)  # of a table row: header, value
    words: list[Word] = field(default_factory=list)


@dataclass
class Page:
    blocks: list[Block]
    title: str = ""
    url: str | None = None
    width: float | None = None
    height: float | None = None
    image: str | None = None  # file name of the picture of the page, next to the result


@dataclass
class Document:
    title: str
    pages: list[Page]
    notes: list[str] = field(default_factory=list)  # what was left out, in plain words

    def to_json(self) -> dict[str, Any]:
        return asdict(self)

    @staticmethod
    def from_json(data: dict[str, Any]) -> "Document":
        pages = [
            Page(**{**p, "blocks": [Block(**{**b, "cells": [tuple(c) for c in b["cells"]],
                                             "words": [tuple(w) for w in b["words"]]}) for b in p["blocks"]]})
            for p in data["pages"]
        ]  # fmt: skip
        return Document(data["title"], pages, list(data["notes"]))


def row_block(cells: list[tuple[str, str]], group: int) -> Block | None:
    """A table row as a sentence: "Plan: Nest 100; Speed: 100 Mbps". Empty cells say nothing."""
    filled = [(h.strip(), v.strip()) for h, v in cells if v.strip()]
    if not filled:
        return None
    text = "; ".join(f"{h}: {v}" if h and h != v else v for h, v in filled)
    return Block("tr", text, group=group, cells=filled)
