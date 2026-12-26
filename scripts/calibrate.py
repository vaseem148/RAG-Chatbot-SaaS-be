"""Find the weights of the gate (sanad/engine/gate.py) and print how often it is right.

    uv run python -m scripts.calibrate prepare      # once: knowledge of three bots, about a minute
    uv run python -m scripts.calibrate collect handbook | kuruvi | squad
    uv run python -m scripts.calibrate fit

Three sets of questions, each with and without an answer in the knowledge:

* handbook, kuruvi: written by hand for the documents of the demo company, in five languages.
* squad: SQuAD 2.0 (CC BY-SA 4.0), whole articles. A question counts as unanswerable when its paragraph is
  taken away: the rest of the article is still there, as with a real company that has not written about
  something. The trick questions of SQuAD 2 are reported as well, but the weights do not learn from them.
"""

import asyncio
import functools
import json
import random
import sys
import time
from typing import Any
from uuid import uuid4

import httpx
import numpy as np

from sanad import knowledge
from sanad.core.config import ROOT, Settings
from sanad.core.db import Database, migrate, resolve_database_url
from sanad.core.events import EventHub
from sanad.core.fetch import Fetcher
from sanad.core.jobs import JobRunner
from sanad.core.logging import configure_logging
from sanad.core.ratelimit import RateLimiter
from sanad.demo import build
from sanad.engine import gate, lang
from sanad.engine.answer import weigh
from sanad.engine.models import LocalModels
from sanad.engine.passages import Passage, search_lexemes
from sanad.engine.search import search
from sanad.engine.text import sentences, tsvector
from sanad.services import Services

CACHE = ROOT / ".cache"
SQUAD = CACHE / "squad2-dev.json"
SQUAD_URL = "https://rajpurkar.github.io/SQuAD-explorer/dataset/dev-v2.0.json"
ARTICLES, QUESTIONS = 9, 60


async def open_app() -> Services:
    configure_logging("WARNING")
    settings = Settings(env="test", database_url=None, embedded_pg_dir=str(CACHE / "calibration-pg"), ai="off")
    url = await asyncio.to_thread(resolve_database_url, settings)
    await migrate(url)
    db = Database(url)
    await db.open()
    models = LocalModels(settings.models_dir, settings.threads)
    await models.prepare()
    app = Services(settings, db, models, None, EventHub(url), JobRunner(db), Fetcher(private=True), RateLimiter())  # type: ignore[arg-type]
    app.jobs.on("read_source", functools.partial(knowledge.read_source, app))
    return app


async def bot_named(app: Services, name: str) -> Any:
    return await app.db.fetchrow("SELECT * FROM bot WHERE name = $1", name)


async def prepare(app: Services) -> None:
    await app.db.execute("DELETE FROM workspace")
    workspace = await app.db.fetchval(
        "INSERT INTO workspace (name, plan) VALUES ('Calibration', 'business') RETURNING id"
    )
    for name in ("handbook", "kuruvi", "squad"):
        await app.db.execute("INSERT INTO bot (workspace_id, public_key, name) VALUES ($1, $2, $2)", workspace, name)
    await build.add_staff_sources(app, await bot_named(app, "handbook"))
    await build.add_customer_sources(app, await bot_named(app, "kuruvi"))
    bot = await bot_named(app, "squad")
    for no, article in enumerate(_articles(), start=100):
        title = article["title"].replace("_", " ")
        source = await app.db.fetchval(
            """INSERT INTO source (workspace_id, bot_id, no, kind, title, status, version)
               VALUES ($1, $2, $3, 'txt', $4, 'ready', 1) RETURNING id""", workspace, bot["id"], no, title)  # fmt: skip
        number, passages = 0, []
        for order, paragraph in enumerate(article["paragraphs"]):
            parts = []
            for start, end in sentences(paragraph["context"]):
                number += 1
                parts.append({"n": number, "t": paragraph["context"][start:end], "k": "p"})
            passages.append(Passage(order, 1, title, parts))
        vectors = await app.models.embed_passages([p.search_text for p in passages])
        for p, vector in zip(passages, vectors, strict=True):
            stems = search_lexemes(p)
            await app.db.execute(
                """INSERT INTO passage (id, workspace_id, bot_id, source_id, version, live, ord, page_no, heading, sentences,
                     text, words, lexemes, embedding)
                   VALUES ($1, $2, $3, $4, 1, true, $5, 1, $6, $7, $8, $9, $10::text::tsvector, $11)""",
                uuid4(), workspace, bot["id"], source, p.ord, p.heading, p.sentences, p.text, len(stems), tsvector(stems), vector,
            )  # fmt: skip


def _articles() -> list[Any]:
    data = json.loads(SQUAD.read_text(encoding="utf-8"))["data"]
    return random.Random(5).sample(data, ARTICLES)


def _squad_questions() -> list[tuple[str, str, str]]:
    asked = [
        (q["question"], p["context"], q["is_impossible"])
        for a in _articles()
        for p in a["paragraphs"]
        for q in p["qas"]
    ]
    pick = random.Random(7)
    real = pick.sample([a for a in asked if not a[2]], QUESTIONS)
    trick = pick.sample([a for a in asked if a[2]], QUESTIONS)
    return (
        [(q, c, "answer") for q, c, _ in real]
        + [(q, c, "removed") for q, c, _ in real]
        + [(q, c, "trick") for q, c, _ in trick]
    )


async def collect(app: Services, name: str) -> None:
    bot = await bot_named(app, name)
    if name == "squad":
        items = [(q, "en", kind, context) for q, context, kind in _squad_questions()]
    else:
        file = ROOT / "scripts" / "data" / f"{name}_questions.json"
        data = json.loads(file.read_text(encoding="utf-8"))
        items = [(q, code, kind, "") for kind in ("answer", "unknown") for code, qs in data[kind].items() for q in qs]
    out, clock = [], time.perf_counter()
    for question, code, kind, context in items:
        language = lang.detect(question)
        found = await search(app.db, app.models, bot["id"], question, language)
        if kind == "removed":
            found.candidates = [c for c in found.candidates if c.sentences[0]["t"] not in context]
        verdict = await weigh(app.models, found, question, "balanced")
        best = found.judged[0] if found.judged else None
        s = verdict.signals
        out.append({"question": question, "language": code, "detected": language, "kind": kind,
                    "judge": s.judge, "reader": s.reader, "stranger": s.stranger,
                    "words": found.missing, "passage": best.text[:160] if best else ""})  # fmt: skip
    (CACHE / f"signals-{name}.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"{name}: {len(out)} questions in {time.perf_counter() - clock:.0f} s")


def _load(name: str) -> list[dict[str, Any]]:
    """`has` is what the question set says, not what the gate thought."""
    rows = json.loads((CACHE / f"signals-{name}.json").read_text(encoding="utf-8"))
    return [{**r, "has": r["kind"] == "answer"} for r in rows]


def _signals(row: dict[str, Any]) -> gate.Signals:
    return gate.Signals(row["judge"], row["reader"], row["stranger"], row["detected"] == "en")


def _fit(sets: list[list[dict[str, Any]]], use: list[int], strength: float = 0.002) -> np.ndarray[Any, Any]:
    """Logistic regression. Every set counts the same, and so do both answers inside a set."""
    x, y, weight = [], [], []
    for rows in sets:
        rows = [r for r in rows if not r["stranger"]]
        share = sum(r["has"] for r in rows) / len(rows)
        for r in rows:
            x.append([gate.features(_signals(r))[i] for i in use])
            y.append(float(r["has"]))
            weight.append((0.5 / share if r["has"] else 0.5 / (1 - share)) / len(rows))
    a, b, c = np.array(x), np.array(y), np.array(weight) / sum(weight)
    w = np.zeros(len(use))
    keep = np.array([0.0 if i == 2 else 1.0 for i in use])  # the constant is free
    for _ in range(20_000):
        p = 1 / (1 + np.exp(-(a @ w)))
        w -= 0.5 * (a.T @ ((p - b) * c) + strength * keep * w)
    full = np.zeros(3)
    full[use] = w
    return full


def _rates(rows: list[dict[str, Any]], needed: float) -> str:
    known = [gate.chance(_signals(r)) >= needed for r in rows if r["has"]]
    unknown = [gate.chance(_signals(r)) < needed for r in rows if not r["has"]]
    share = lambda values: f"{sum(values):3d}/{len(values):<3d} {np.mean(values):4.0%}" if values else "      -     "  # noqa: E731
    return f"{share(known)}   {share(unknown)}"


def fit() -> None:
    data = {n: _load(n) for n in ("handbook", "kuruvi", "squad")}
    squad = [r for r in data["squad"] if r["kind"] != "trick"]
    english = [[r for r in data[n] if r["detected"] == "en"] for n in ("handbook", "kuruvi")]
    others = [[r for r in data[n] if r["detected"] != "en"] for n in ("handbook", "kuruvi")]
    gate.ENGLISH = tuple(np.round(_fit([*english, squad], [0, 1, 2]), 2).tolist())  # type: ignore[assignment]
    gate.OTHERS = tuple(np.round(_fit(others, [0, 2]), 2).tolist())  # type: ignore[assignment]
    print(f"ENGLISH = {gate.ENGLISH}\nOTHERS = {gate.OTHERS}\n")
    print(f"{'':28}{'answers when it can':>20}   says it does not know")
    groups = [
        ("handbook, English", english[0]), ("kuruvi, English", english[1]), ("squad, paragraph removed", squad),
        ("squad, trick questions", [r for r in data["squad"] if r["kind"] == "trick"]),
        *((f"both, {lang.LANGUAGES[c]}"[:27], [r for rows in others for r in rows if r["language"] == c]) for c in ("ta", "tl", "hi", "ar")),
    ]  # fmt: skip
    for strictness, needed in gate.NEEDED.items():
        print(f"\n{strictness} (needs {needed})")
        for name, rows in groups:
            print(f"  {name:28}{_rates(rows, needed)}")
    if "-v" in sys.argv:
        rows = [r for n in ("handbook", "kuruvi") for r in data[n]]
        for r in sorted(rows, key=lambda r: -gate.chance(_signals(r))):
            c = gate.chance(_signals(r))
            if (c >= 0.5) != r["has"]:
                print(
                    "WRONG",
                    "A" if r["has"] else "-",
                    f"{c:.2f} j{r['judge']:.2f} r{r['reader']} {r['stranger']}",
                    r["question"],
                    r["words"],
                    "|",
                    r["passage"][:90].replace("\n", " / "),
                )


async def main() -> None:
    command = sys.argv[1] if len(sys.argv) > 1 else "fit"
    if command == "fit":
        fit()
        return
    if not SQUAD.exists():
        SQUAD.parent.mkdir(parents=True, exist_ok=True)
        SQUAD.write_bytes(httpx.get(SQUAD_URL, follow_redirects=True, timeout=60).raise_for_status().content)
    app = await open_app()
    try:
        if command == "prepare":
            await prepare(app)
        for name in sys.argv[2:] if command == "collect" else []:
            await collect(app, name)
    finally:
        app.models.close()  # type: ignore[attr-defined]
        await app.db.close()


if __name__ == "__main__":
    asyncio.run(main())
