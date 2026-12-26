"""Claude is far away: a small server speaks its protocol, and Sanad has to check what comes back."""

import json
from typing import Any

import anthropic
import httpx2
import pytest
from conftest import Browser
from fastapi import FastAPI

from sanad.core.config import Settings
from sanad.engine.answer import Answer, Asker, answer
from sanad.engine.claude import Claude
from sanad.services import Services

RULES = b"# Returns\n\nYou can send things back within 30 days. We pay the postage.\n\nGift cards cannot be returned.\n"


def stream(blocks: list[tuple[str, list[int]]], stop: str = "end_turn") -> bytes:
    """An answer as the API streams it: (text, positions of the cited sentences in the first search result)."""
    message = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-opus-5-6", "content": [], "stop_reason": None,
               "stop_sequence": None, "usage": {"input_tokens": 1000, "output_tokens": 1}}  # fmt: skip
    out: list[dict[str, Any]] = [{"type": "message_start", "message": message}]
    for index, (text, cited) in enumerate(blocks):
        out.append({"type": "content_block_start", "index": index, "content_block": {"type": "text", "text": ""}})
        for at in cited:
            place = {"type": "search_result_location", "cited_text": "", "source": "s", "title": "t", "search_result_index": 0,
                     "start_block_index": at, "end_block_index": at + 1}  # fmt: skip
            out.append(
                {"type": "content_block_delta", "index": index, "delta": {"type": "citations_delta", "citation": place}}
            )
        half = len(text) // 2
        out += [
            {"type": "content_block_delta", "index": index, "delta": {"type": "text_delta", "text": t}}
            for t in (text[:half], text[half:])
        ]
        out.append({"type": "content_block_stop", "index": index})
    out.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop, "stop_sequence": None},
            "usage": {"output_tokens": 100},
        }
    )
    out.append({"type": "message_stop"})
    return "".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n" for e in out).encode()


class Stage:
    """A bot that knows RULES, and a Claude that says what the test tells it to."""

    def __init__(self, services: Services, client: Browser) -> None:
        self.services, self.client = services, client
        self.sent: list[dict[str, Any]] = []
        self.status, self.body = 200, b""
        transport = httpx2.MockTransport(self._reply)
        sdk = anthropic.AsyncAnthropic(
            api_key="test",
            max_retries=0,
            http_client=httpx2.AsyncClient(transport=transport),
            base_url="http://claude.test",
        )
        self.claude = Claude(Settings(env="test", ai="off", _env_file=None), sdk)

    def _reply(self, request: httpx2.Request) -> httpx2.Response:
        self.sent.append(json.loads(request.content))
        return httpx2.Response(self.status, headers={"content-type": "text/event-stream"}, content=self.body)

    async def ask(self, question: str, *blocks: tuple[str, list[int]], stop: str = "end_turn") -> Answer:
        self.body = stream(list(blocks), stop)
        asker = Asker(self.client.bot, "Corner Shop", "balanced", "", True)  # type: ignore[arg-type]
        async for event in answer(self.services.db, self.services.models, self.claude, asker, question):
            if isinstance(event, Answer):
                return event
        raise AssertionError("no answer")


@pytest.fixture
async def stage(app: FastAPI, client: Browser, services: Services) -> Stage:
    await client.ok("POST", f"{client.desk}/sources", files={"file": ("returns.md", RULES)})
    await services.jobs.drain()
    return Stage(services, client)


async def test_a_statement_with_its_sentence(stage: Stage) -> None:
    done = await stage.ask("Can I send things back within 30 days?", ("Yes, within 30 days.", [0]))
    assert (done.outcome, done.writer) == ("answered", "claude")
    assert [p["t"] for p in done.parts] == ["Yes, within 30 days."]
    assert done.citations[0]["quote"].startswith("You can send things back within 30 days.")
    assert done.bill.tokens_in == 1000
    assert done.bill.cost_usd == pytest.approx((1000 * 4 + 100 * 20) / 1_000_000)


async def test_a_number_that_is_not_in_the_source_is_not_shown(stage: Stage) -> None:
    done = await stage.ask(
        "Can I send things back within 30 days?", ("Yes, within 30 days. ", [0]), ("The postage of ₹80 is on us.", [1])
    )
    assert "80" not in done.text
    assert [c["ok"] for c in done.trace["checks"]] == [True, False]


async def test_a_statement_without_a_source_is_not_shown(stage: Stage) -> None:
    question = "Can I send things back within 30 days?"
    done = await stage.ask(
        question, ("Yes, within 30 days. ", [0]), ("Our staff is known to be very friendly to everybody who calls.", [])
    )
    assert "friendly" not in done.text


async def test_nothing_proved_means_i_do_not_know(stage: Stage) -> None:
    done = await stage.ask("Can I send things back within 30 days?", ("You get a refund in 90 days by cheque.", [0]))
    assert done.outcome == "unknown"


async def test_no_answer_is_never_shown_as_text(stage: Stage) -> None:
    done = await stage.ask("Can I send things back within 30 days?", ("NO_ANSWER", []))
    assert done.outcome == "unknown"
    assert "NO_ANSWER" not in done.text


async def test_the_part_that_is_missing(stage: Stage) -> None:
    done = await stage.ask(
        "Can I send things back within 30 days, and to which address?",
        ("You can send things back within 30 days.", [0]),
        ("\nMISSING: I do not know the address.", []),
    )
    assert done.outcome == "partly"
    assert done.parts[-1] == {"k": "missing", "t": "I do not know the address.", "new": True}


@pytest.mark.parametrize("stop", ["refusal", "schema_enforcement_failed"])
async def test_a_refusal_becomes_a_quote(stage: Stage, stop: str) -> None:
    done = await stage.ask("Can I send things back within 30 days?", stop=stop)
    assert (done.outcome, done.writer) == ("answered", "quote")


async def test_when_claude_is_down_the_sources_are_quoted(stage: Stage) -> None:
    stage.status = 500
    for _ in range(3):
        done = await stage.ask("Can I send things back within 30 days?", ("ignored", [0]))
        assert (done.outcome, done.writer) == ("answered", "quote")
    assert not stage.claude.on  # three failures in a row: a minute of rest, visitors do not wait for it
    calls = len(stage.sent)
    await stage.ask("Can I send things back within 30 days?")
    assert len(stage.sent) == calls


async def test_what_is_sent(stage: Stage) -> None:
    await stage.ask("Can I send things back within 30 days?", ("Yes, within 30 days.", [0]))
    sent = stage.sent[0]
    results = [c for c in sent["messages"][0]["content"] if c["type"] == "search_result"]
    assert results
    assert all(r["citations"] == {"enabled": True} for r in results)
    assert "tools" not in sent
    assert "temperature" not in sent


async def test_a_question_far_from_everything_costs_nothing(stage: Stage) -> None:
    done = await stage.ask("Zebra telescope volcano?", ("ignored", [0]))
    assert done.outcome == "unknown"
    assert stage.sent == []
