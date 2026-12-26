"""Find the passages that may answer a question.

1. Search by meaning: the 40 passages whose vectors are nearest. The search is exact, not an index that
   guesses: one bot has thousands of passages, not millions, and PostgreSQL compares them all in
   milliseconds.
2. Search by words: BM25 over word stems, for names, numbers and PIN codes that vectors blur.
3. The two lists are merged by rank (reciprocal rank fusion).
4. The judge reads the best ones together with the question, first six, and six more if none is clear.

Every step is kept in a trace. The owner sees it in the playground, for each answer.
"""

import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sanad.core.db import Database
from sanad.engine import lang
from sanad.engine.models import Models, Vector
from sanad.engine.passages import join_sentences
from sanad.engine.text import lexemes

NEAREST = 40
FIRST_LOOK = 6
SECOND_LOOK = 12
CLEAR = 1.0  # a score of the judge that needs no second look
RANK_CONSTANT = 60

NEAREST_SQL = """
SELECT id, (1 - (embedding <=> $2))::float4 AS score FROM passage WHERE bot_id = $1 AND live
ORDER BY embedding <=> $2, id LIMIT $3
"""

# BM25 in two rounds. Taking a tsvector apart is slow, so the first round only looks which words are there and
# scores as if each stood there once. The best LOOKED_INTO are then counted properly.
LOOKED_INTO = 400
WORDS_SQL = f"""
WITH total AS (SELECT count(*)::float8 AS n, greatest(avg(words), 1)::float8 AS average FROM passage WHERE bot_id = $1 AND live),
asked AS (
  SELECT lexeme, ('''' || replace(replace(lexeme, E'\\\\', E'\\\\\\\\'), '''', '''''') || '''')::tsquery AS query
  FROM unnest($2::text[]) AS lexeme
),
present AS MATERIALIZED (
  SELECT p.id, p.words, a.lexeme FROM passage p JOIN asked a ON p.lexemes @@ a.query
  WHERE p.bot_id = $1 AND p.live AND p.lexemes @@ $3::tsquery
),
rare AS MATERIALIZED (
  SELECT lexeme, ln(1 + (n - count(*) + 0.5) / (count(*) + 0.5)) AS weight FROM present, total GROUP BY lexeme, n
),
best AS MATERIALIZED (
  SELECT h.id FROM present h JOIN rare r USING (lexeme) CROSS JOIN total GROUP BY h.id
  ORDER BY sum(r.weight * 2.2 / (1 + 1.2 * (0.25 + 0.75 * h.words / total.average))) DESC, h.id LIMIT {LOOKED_INTO}
),
hit AS (
  SELECT p.id, p.words, t.lexeme, cardinality(t.positions)::float8 AS often
  FROM best JOIN passage p USING (id) CROSS JOIN LATERAL unnest(p.lexemes) AS t (lexeme, positions, weights)
  WHERE t.lexeme = ANY ($2::text[])
)
SELECT h.id, sum(r.weight * h.often * 2.2 / (h.often + 1.2 * (0.25 + 0.75 * h.words / total.average)))::float4 AS score,
       array_agg(h.lexeme) AS matched
FROM hit h JOIN rare r USING (lexeme) CROSS JOIN total
GROUP BY h.id ORDER BY score DESC, h.id LIMIT $4
"""

LOAD_SQL = """
SELECT p.id, p.source_id, p.page_no, p.heading, p.sentences, p.text, s.no AS source_no, s.title, s.kind, s.muted,
       s.open_to_visitors, g.url, g.title AS page_title
FROM passage p JOIN source s ON s.id = p.source_id LEFT JOIN source_page g ON g.source_id = s.id AND g.no = p.page_no
WHERE p.id = ANY ($1::uuid[])
"""


@dataclass
class Candidate:
    id: str
    source_no: int
    title: str
    kind: str
    page_no: int
    heading: str
    sentences: list[dict[str, Any]]
    text: str
    open: bool = True
    by_meaning: tuple[int, float] | None = None  # rank, score
    by_words: tuple[int, float] | None = None
    matched: list[str] = field(default_factory=list)
    fused: float = 0.0
    score: float | None = None  # of the judge
    url: str | None = None
    page_title: str = ""

    @property
    def search_text(self) -> str:
        return f"{self.heading}\n{self.text}" if self.heading else self.text


@dataclass
class Found:
    question: str  # what was searched, with the meaning of Tamil words in Latin letters added
    language: str
    vector: Vector
    candidates: list[Candidate]  # judged ones first, best first
    missing: list[str]  # words of the question that no passage of this bot contains
    ms: dict[str, int]

    @property
    def judged(self) -> list[Candidate]:
        return [c for c in self.candidates if c.score is not None]

    @property
    def best(self) -> float:
        return max((c.score for c in self.judged if c.score is not None), default=-20.0)


def searchable(question: str, language: str, before: str = "") -> str:
    """The question as the models should read it. `before` is the question it follows up on."""
    text = f"{before} {question}".strip() if before else question
    if language == "tl":
        meaning = lang.english_meaning(text)
        if meaning and meaning != text.lower():
            return f"{meaning} ({text})"
    return text


async def search(
    db: Database,
    models: Models,
    bot_id: object,
    question: str,
    language: str,
    before: str = "",
    *,
    quoting: bool = True,
) -> Found:
    """`quoting`: the visitor will read the passage itself, so a language they may not know counts less."""
    ms: dict[str, int] = {}
    clock = time.perf_counter()

    def lap(name: str) -> None:
        nonlocal clock
        now = time.perf_counter()
        ms[name] = round((now - clock) * 1000)
        clock = now

    text = searchable(question, language, before)
    vector = await models.embed_question(text)
    lap("embed")
    near = await db.fetch(NEAREST_SQL, bot_id, vector, NEAREST)
    lap("meaning")
    stems = list(dict.fromkeys(lexemes(text)))
    same = await _by_words(db, bot_id, stems)
    lap("words")

    merged: dict[str, Candidate] = {}
    for rank, row in enumerate(near, start=1):
        merged[str(row["id"])] = _empty(str(row["id"]))
        merged[str(row["id"])].by_meaning = (rank, round(row["score"], 4))
    for rank, row in enumerate(same, start=1):
        candidate = merged.setdefault(str(row["id"]), _empty(str(row["id"])))
        candidate.by_words, candidate.matched = (rank, round(row["score"], 2)), list(row["matched"])
    for c in merged.values():
        c.fused = sum(1 / (RANK_CONSTANT + r[0]) for r in (c.by_meaning, c.by_words) if r)
    ranked = sorted(merged.values(), key=lambda c: (-c.fused, c.id))[: SECOND_LOOK + 8]
    rows = {str(r["id"]): r for r in await db.fetch(LOAD_SQL, [c.id for c in ranked])}
    ranked = [c for c in ranked if c.id in rows and _fill(c, rows[c.id])]
    lap("load")

    await _judge(models, text, ranked[:FIRST_LOOK])
    if max((c.score or -20.0 for c in ranked[:FIRST_LOOK]), default=-20.0) < CLEAR:
        await _judge(models, text, ranked[FIRST_LOOK:SECOND_LOOK])
    if quoting:
        for c in ranked:
            if c.score is not None:
                c.score = round(c.score - foreign(language, lang.detect(c.text)), 3)
    ranked.sort(key=lambda c: (c.score is None, -(c.score or 0.0), -c.fused))
    lap("judge")
    matched = {w for row in same for w in row["matched"]}
    return Found(text, language, vector, ranked, [w for w in stems if w not in matched], ms)


def foreign(asked: str, written: str) -> float:
    """What a passage loses when the visitor may not be able to read it."""
    if written in (asked, "en") or (asked, written) == ("ta", "tl"):
        return 0.0
    return 0.5 if (asked, written) == ("tl", "ta") else 2.0


async def _by_words(db: Database, bot_id: object, stems: Sequence[str]) -> list[Any]:
    if not stems:
        return []
    query = " | ".join("'" + s.replace("\\", "\\\\").replace("'", "''") + "'" for s in stems[:40])
    return await db.fetch(WORDS_SQL, bot_id, list(stems[:40]), query, NEAREST)


async def _judge(models: Models, question: str, candidates: Sequence[Candidate]) -> None:
    scores = await models.judge(question, [c.search_text for c in candidates])
    for candidate, score in zip(candidates, scores, strict=True):
        candidate.score = round(score, 3)


def _empty(identity: str) -> Candidate:
    return Candidate(identity, 0, "", "", 0, "", [], "")


def _fill(candidate: Candidate, row: Any) -> bool:
    """Take over the texts. Sentences that the owner marked as outdated are left out."""
    muted = set(row["muted"])
    sentences = [s for s in row["sentences"] if s["n"] not in muted]
    if not sentences:
        return False
    candidate.source_no, candidate.title, candidate.kind = row["source_no"], row["title"], row["kind"]
    candidate.page_no, candidate.heading, candidate.open = row["page_no"], row["heading"], row["open_to_visitors"]
    candidate.url, candidate.page_title = row["url"], row["page_title"] or ""
    candidate.sentences = sentences
    candidate.text = row["text"] if len(sentences) == len(row["sentences"]) else join_sentences(sentences)
    return True
