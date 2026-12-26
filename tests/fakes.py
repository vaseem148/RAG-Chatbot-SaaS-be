"""Stand-ins for the parts that are slow, big or far away."""

import hashlib
import re
from collections.abc import Callable, Sequence
from typing import Any

import httpx
import numpy as np

from sanad.engine.models import Span
from sanad.engine.text import lexemes, words


class WordModels:
    """The same interface as the real models, built from shared words.

    A vector is a bag of hashed word stems in which numbers count little, as with real models, and the judge counts how many words of the question a passage has.
    That is enough to test everything around the models. The models themselves are tested in test_models.py.
    """

    ready = True

    async def prepare(self) -> None:
        return

    def _vector(self, text: str) -> np.ndarray[Any, Any]:
        out = np.zeros(384, dtype=np.float32)
        for stem in lexemes(text):
            digest = hashlib.sha256(stem.encode()).digest()
            out[int.from_bytes(digest[:4], "big") % 384] += 0.3 if stem[0].isdigit() else 1.0
        out[0] += 0.05
        return out / np.linalg.norm(out)

    async def embed_question(self, text: str) -> Any:
        return self._vector(text)

    async def embed_passages(self, texts: Sequence[str]) -> Any:
        return np.stack([self._vector(t) for t in texts]) if texts else np.zeros((0, 384), dtype=np.float32)

    async def judge(self, question: str, passages: Sequence[str]) -> list[float]:
        asked = set(lexemes(question))
        return [12.0 * len(asked & set(lexemes(p))) / max(1, len(asked)) - 6.0 for p in passages]

    async def read(self, question: str, passages: Sequence[str]) -> list[Span]:
        """The first number of the best passage, when the question has most of its words in it."""
        out = []
        asked = set(lexemes(question))
        for p in passages:
            found = re.search(r"\d[\d,.]*\d|\d", p)
            share = len(asked & set(lexemes(p))) / max(1, len(asked))
            start, end = found.span() if found else (0, min(len(p), 12))
            out.append(Span(start, end, 16.0 * share - 8.0))
        return out


def network(pages: dict[str, tuple[int, str, str]], seen: list[httpx.Request] | None = None) -> httpx.MockTransport:
    """Websites by host and path: {"shop.example/": (200, "text/html", "<p>...")}."""

    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        host = request.headers["host"]
        status, kind, body = pages.get(f"{host}{request.url.path}", (404, "text/html", "not here"))
        return httpx.Response(status, headers={"content-type": kind}, content=body.encode())

    return httpx.MockTransport(answer)


def handler(work: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(work)


def said(text: str) -> set[str]:
    return set(words(text))
