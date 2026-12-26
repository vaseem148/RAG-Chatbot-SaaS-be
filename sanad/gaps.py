"""Questions without an answer, grouped by meaning.

"Is there a discount for seniors?" and "senior citizen ku discount iruka?" are one gap that was asked twice.
When somebody writes the answer, it becomes a source, and Sanad asks itself all the questions of the group
again: only what it can really answer now is reported as answered.
"""

from typing import Any
from uuid import UUID

import numpy as np

from sanad import knowledge, webhooks
from sanad.core.db import Conn, Row
from sanad.core.events import publish
from sanad.core.jobs import Job, enqueue
from sanad.engine.answer import Answer, Asker, answer
from sanad.services import Services

SAME_QUESTION = 0.93  # cosine; lower values put different questions into one gap


async def remember(conn: Conn, bot: Row, conversation_id: UUID | None, question: str, done: Answer) -> UUID:
    if done.vector is None:
        raise ValueError("only a question that was searched can be a gap")
    near = await conn.fetchrow(
        """SELECT id, status, (1 - (embedding <=> $2))::float4 AS score FROM gap WHERE bot_id = $1 AND status <> 'answered'
           ORDER BY embedding <=> $2 LIMIT 1""",
        bot["id"], done.vector,
    )  # fmt: skip
    if near is not None and near["score"] >= SAME_QUESTION:
        gap_id: UUID = near["id"]
        await conn.execute("UPDATE gap SET times = times + 1, last_asked_at = now() WHERE id = $1", gap_id)
    else:
        number = await conn.fetchval(
            "UPDATE workspace SET gap_no = gap_no + 1 WHERE id = $1 RETURNING gap_no", bot["workspace_id"]
        )
        gap_id = await conn.fetchval(
            """INSERT INTO gap (workspace_id, bot_id, no, question, language, embedding, closest)
               VALUES ($1, $2, $3, $4, $5, $6, $7) RETURNING id""",
            bot["workspace_id"], bot["id"], number, question, done.language, np.asarray(done.vector), done.closest,
        )  # fmt: skip
        await webhooks.emit(
            conn, bot["workspace_id"], "gap.opened", {"gap": number, "question": question, "language": done.language}
        )
    await conn.execute(
        "INSERT INTO gap_question (workspace_id, gap_id, conversation_id, question, language) VALUES ($1, $2, $3, $4, $5)",
        bot["workspace_id"], gap_id, conversation_id, question, done.language,
    )  # fmt: skip
    await publish(conn, bot["workspace_id"], "gap", id=gap_id)
    return gap_id


async def write_answer(conn: Conn, bot: Row, gap: Row, question: str, text: str, account_id: UUID | None) -> UUID:
    """Store the answer as a source. The check waits until the source has been read."""
    qa_id = await knowledge.write_answer(conn, bot, question, text, account_id)
    await conn.execute(
        "UPDATE gap SET status = 'checking', qa_id = $2, question = $3, settled_by = $4, settled_at = now() WHERE id = $1",
        gap["id"], qa_id, question, account_id,
    )  # fmt: skip
    await conn.execute("UPDATE gap_question SET now_answered = NULL WHERE gap_id = $1", gap["id"])
    await enqueue(conn, "check_gap", {"gap": str(gap["id"])}, dedupe=f"check_gap:{gap['id']}", max_attempts=8)
    await publish(conn, bot["workspace_id"], "gap", id=gap["id"], status="checking")
    return qa_id


async def check(app: Services, job: Job) -> None:
    gap = await app.db.fetchrow("SELECT * FROM gap WHERE id = $1", UUID(job.payload["gap"]))
    if gap is None or gap["status"] != "checking":
        return
    waiting = await app.db.fetchval(
        "SELECT count(*) FROM source WHERE bot_id = $1 AND kind = 'qa' AND status <> 'ready' AND status <> 'failed'",
        gap["bot_id"],
    )
    if waiting:
        raise RuntimeError("the new answer has not been read yet")  # the queue comes back in a moment
    bot: Any = await app.db.fetchrow("SELECT * FROM bot WHERE id = $1", gap["bot_id"])
    rows = await app.db.fetch(
        "SELECT * FROM gap_question WHERE gap_id = $1 ORDER BY created_at DESC LIMIT 40", gap["id"]
    )
    source = await app.db.fetchval("SELECT no FROM source WHERE bot_id = $1 AND kind = 'qa'", gap["bot_id"])
    asked = {(r["question"], r["language"]) for r in rows} | {(gap["question"], gap["language"])}
    works: dict[tuple[str, str], bool] = {}
    for question, language in asked:
        async for event in answer(
            app.db,
            app.models,
            None,
            Asker(bot["id"], bot["name"], bot["strictness"]),
            question,
            default_language=language,
        ):
            if isinstance(event, Answer):
                works[question, language] = event.outcome != "unknown" and any(
                    c["src"] == source for c in event.citations
                )
    async with app.db.transaction() as conn:
        for row in rows:
            await conn.execute(
                "UPDATE gap_question SET now_answered = $2 WHERE id = $1",
                row["id"],
                works[row["question"], row["language"]],
            )
        # Answered when most people would get the new answer; otherwise it stays open and shows which ones fail.
        good = sum(works[r["question"], r["language"]] for r in rows)
        settled = good * 2 >= len(rows) if rows else works[gap["question"], gap["language"]]
        await conn.execute("UPDATE gap SET status = $2 WHERE id = $1", gap["id"], "answered" if settled else "open")
        await publish(conn, gap["workspace_id"], "gap", id=gap["id"], status="answered" if settled else "open")
