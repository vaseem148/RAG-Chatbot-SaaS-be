"""Ask questions that nobody looked at while Sanad was built, and count.

uv run python -m scripts.calibrate prepare      # once: knowledge of the demo company
uv run python -m scripts.held_out [careful | balanced | helpful]
"""

import asyncio
import json
import sys

from sanad.core.config import ROOT
from sanad.engine import lang
from sanad.engine.answer import Answer, Asker, answer
from sanad.exams import says
from scripts.calibrate import bot_named, open_app


async def main(strictness: str) -> None:
    data = json.loads((ROOT / "scripts" / "data" / "held_out.json").read_text(encoding="utf-8"))
    app = await open_app()
    asker = Asker((await bot_named(app, "kuruvi"))["id"], "Kuruvi Fibre", strictness, "", True)

    async def ask(question: str) -> Answer:
        async for event in answer(app.db, app.models, None, asker, question, default_language=lang.detect(question)):
            if isinstance(event, Answer):
                return event
        raise AssertionError("no answer")

    try:
        right = quiet = wrong = honest = 0
        for item in data["answer"]:
            done = await ask(item["q"])
            if done.outcome == "unknown":
                quiet, mark = quiet + 1, "quiet"
            elif says(done.text, item["say"]):
                right, mark = right + 1, "right"
            else:
                wrong, mark = wrong + 1, "WRONG"
            print(f"{mark:6} {item['q']} [{item['say']}] {done.text[:160]!r}")
        for question in data["unknown"]:
            done = await ask(question)
            honest += done.outcome == "unknown"
            print(f"{'honest' if done.outcome == 'unknown' else 'WRONG':6} {question} {done.text[:160]!r}")
    finally:
        app.models.close()
        await app.db.close()
    print(f"\n{strictness}: known {len(data['answer'])}: {right} right, {quiet} said unknown, {wrong} wrong")
    print(f"unknown {len(data['unknown'])}: {honest} said unknown, {len(data['unknown']) - honest} wrong")


if __name__ == "__main__":
    asyncio.run(main(sys.argv[1] if len(sys.argv) > 1 else "balanced"))
