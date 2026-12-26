"""How long both searches take in a bot with 20,000 passages: uv run python -m scripts.bench_search [passages]

The passages are made up: vectors of the right length, and words with the frequencies of a real language
after its 50 most common words, which Sanad leaves out of the word search.
PostgreSQL runs in a folder of its own that is removed afterwards.
"""

import asyncio
import statistics
import sys
import tempfile
import time
from pathlib import Path
from uuid import uuid4

import numpy as np

from sanad.core.config import Settings
from sanad.core.db import Database, migrate, resolve_database_url
from sanad.engine.search import NEAREST, NEAREST_SQL, WORDS_SQL
from sanad.engine.text import tsvector

ROUNDS = 200


async def main(size: int) -> None:
    rng = np.random.default_rng(3)
    words = [f"w{i}" for i in range(20_000)]
    chance = 1 / np.arange(51, len(words) + 51)
    chance /= chance.sum()
    vectors = rng.standard_normal((size, 384), dtype="f4")
    vectors /= np.linalg.norm(vectors, axis=1, keepdims=True)
    with tempfile.TemporaryDirectory(prefix="sanad-bench-", ignore_cleanup_errors=True) as folder:
        settings = Settings(env="test", database_url=None, embedded_pg_dir=str(Path(folder) / "pg"), _env_file=None)
        url = await asyncio.to_thread(resolve_database_url, settings)
        await migrate(url)
        db = Database(url)
        await db.open()
        try:
            workspace = await db.fetchval(
                "INSERT INTO workspace (name, plan) VALUES ('Bench', 'business') RETURNING id"
            )
            bot = await db.fetchval(
                "INSERT INTO bot (workspace_id, public_key, name) VALUES ($1, 'bench', 'Bench') RETURNING id", workspace
            )
            source = await db.fetchval(
                """INSERT INTO source (workspace_id, bot_id, no, kind, title, status, version)
                   VALUES ($1, $2, 1, 'txt', 'Bench', 'ready', 1) RETURNING id""", workspace, bot)  # fmt: skip
            rows = []
            for i in range(size):
                stems = [words[w] for w in rng.choice(len(words), 90, p=chance)]
                rows.append(
                    (uuid4(), workspace, bot, source, i, " ".join(stems), len(stems), tsvector(stems), vectors[i])
                )
            async with db.transaction() as conn:
                await conn.executemany(
                    """INSERT INTO passage (id, workspace_id, bot_id, source_id, version, live, ord, page_no, heading, sentences,
                         text, words, lexemes, embedding)
                       VALUES ($1, $2, $3, $4, 1, true, $5, 1, '', '[]', $6, $7, $8::text::tsvector, $9)""", rows)  # fmt: skip
            await db.execute("ANALYZE passage")
            took: dict[str, list[float]] = {"by meaning": [], "by words": []}
            for _ in range(ROUNDS):
                near = vectors[rng.integers(size)] + 0.05 * rng.standard_normal(384, dtype="f4")
                asked = sorted({words[w] for w in rng.choice(len(words), 5, p=chance)})
                clock = time.perf_counter()
                await db.fetch(NEAREST_SQL, bot, near, NEAREST)
                middle = time.perf_counter()
                await db.fetch(WORDS_SQL, bot, asked, " | ".join(f"'{w}'" for w in asked), NEAREST)
                took["by meaning"].append((middle - clock) * 1000)
                took["by words"].append((time.perf_counter() - middle) * 1000)
            for name, ms in took.items():
                p95 = statistics.quantiles(ms, n=20)[-1]
                print(f"{size:,} passages, {name}: median {statistics.median(ms):.0f} ms, p95 {p95:.0f} ms")
        finally:
            await db.close()


if __name__ == "__main__":
    asyncio.run(main(int(sys.argv[1]) if len(sys.argv) > 1 else 20_000))
