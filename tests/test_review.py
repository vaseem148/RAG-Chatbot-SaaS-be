"""Gaps, exams, webhooks, reports, the public API and the timetable."""

import hashlib
import hmac
import json
from typing import Any

import httpx
from conftest import Browser, add_text, ask, browser
from fastapi import FastAPI
from test_widget import Visitor

from sanad import timetable
from sanad.exams import says
from sanad.services import Services

TEXT = "The red lamp costs 45 euros. The blue lamp costs 60 euros."


async def _visit(app: FastAPI, client: Browser, *questions: str) -> None:
    async with browser(app, "https://www.lamps.example") as http:
        for question in questions:
            await Visitor(http, client.key).ask(question)


async def test_a_gap_is_closed_only_when_the_answer_works(app: FastAPI, client: Browser, services: Services) -> None:
    await add_text(client, services, "lamps.txt", TEXT)
    await _visit(
        app,
        client,
        "Do you repair broken lampshades?",
        "Do you repair broken lampshades?",
        "Do you hire students in summer?",
    )
    gaps = await client.ok("GET", f"{client.desk}/gaps")
    assert [(g["times"], g["question"]) for g in gaps["items"]] == [
        (2, "Do you repair broken lampshades?"),
        (1, "Do you hire students in summer?"),
    ]
    first = gaps["items"][0]["no"]
    # An answer that does not answer: the gap comes back.
    body = {"question": "Opening hours", "answer": "We open at 9."}
    await client.ok("POST", f"{client.desk}/gaps/{first}/answer", json=body)
    await services.jobs.drain()
    assert (await client.ok("GET", f"{client.desk}/gaps/{first}"))["status"] == "open"

    body = {"question": "Do you repair broken lampshades?", "answer": "Yes, we repair lampshades for 20 euros."}
    await client.ok("POST", f"{client.desk}/gaps/{first}/answer", json=body)
    await services.jobs.drain()
    gap = await client.ok("GET", f"{client.desk}/gaps/{first}")
    assert gap["status"] == "answered"
    assert [a["works"] for a in gap["asked"]] == [True, True]
    assert "20 euros" in (await ask(client, "Do you repair broken lampshades?"))["text"]
    written = await client.ok("GET", f"{client.desk}/answers")
    assert len(written) == 1  # the answer that did not help was replaced


async def test_the_playground_makes_no_gaps(client: Browser, services: Services) -> None:
    await add_text(client, services, "lamps.txt", TEXT)
    await ask(client, "Do you repair broken lampshades?")
    assert (await client.ok("GET", f"{client.desk}/gaps"))["items"] == []


async def test_an_exam(client: Browser, services: Services) -> None:
    await add_text(client, services, "lamps.txt", TEXT)
    for question in (
        {"question": "What does the red lamp cost?", "mustSay": ["45"]},
        {"question": "What does the blue lamp cost?", "mustSay": ["6"]},  # 60 is not 6
        {"question": "Do you repair bicycles?", "expect": "unknown"},
        {"question": "What does the red lamp cost, exactly?", "expect": "unknown"},
    ):
        await client.ok("POST", f"{client.desk}/exam/questions", json=question)
    run = await client.ok("POST", f"{client.desk}/exam/run")
    await services.jobs.drain()
    result = await client.ok("GET", f"{client.desk}/exam/runs/{run['no']}")
    assert (result["status"], result["passed"], result["total"]) == ("done", 2, 4)
    why = {r["why"] for r in result["results"] if not r["passed"]}
    assert why == {"Did not say: 6", "Answered, although the sources do not say it"}


async def test_the_exam_runs_again_when_the_knowledge_changes(client: Browser, services: Services) -> None:
    await client.ok("POST", f"{client.desk}/exam/questions", json={"question": "What does the red lamp cost?"})
    await client.ok("PATCH", client.desk, json={"examAuto": True})
    await add_text(client, services, "lamps.txt", TEXT)
    await services.db.execute("UPDATE job SET run_at = now() WHERE kind = 'exam_again'")
    await services.jobs.drain()
    runs = (await client.ok("GET", f"{client.desk}/exam"))["runs"]
    assert [(r["passed"], r["total"]) for r in runs] == [(1, 1)]


def test_a_number_inside_another_one_does_not_count() -> None:
    assert says("It costs ₹500.", "500")
    assert not says("It costs ₹1,500.", "500")
    assert not says("It takes 15 days.", "5 days")
    assert says("Yes, on Sundays.", "sundays")


async def test_webhooks_are_signed_and_repeated(
    app: FastAPI,
    client: Browser,
    services: Services,
    pages: dict[str, tuple[int, str, str]],
    requests: list[httpx.Request],
) -> None:
    await add_text(client, services, "lamps.txt", TEXT)
    pages["hooks.example/in"] = (500, "text/plain", "busy")
    body = {"url": "https://hooks.example/in", "events": ["gap.opened"]}
    hook = (await client.ok("POST", f"/api/ws/{client.ws}/webhooks", json=body))["id"]
    await _visit(app, client, "Do you repair broken lampshades?")
    await services.jobs.drain()
    listing = f"/api/ws/{client.ws}/webhooks/{hook}/deliveries"
    first = (await client.ok("GET", listing))[0]
    assert (first["status"], first["attempts"], first["deliveredAt"]) == (500, 1, None)

    pages["hooks.example/in"] = (200, "text/plain", "ok")
    await services.db.execute("UPDATE job SET run_at = now()")
    await services.jobs.drain()
    second = (await client.ok("GET", listing))[0]
    assert (second["status"], second["attempts"]) == (200, 2)
    assert second["deliveredAt"]

    sent = requests[-1]
    secret = (await client.ok("GET", f"/api/ws/{client.ws}/webhooks"))[0]["secret"]
    signed = f"{sent.headers['x-sanad-timestamp']}.".encode() + sent.content
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    assert sent.headers["x-sanad-signature"] == f"sha256={expected}"
    assert json.loads(sent.content)["data"]["question"] == "Do you repair broken lampshades?"


async def test_the_report_counts(app: FastAPI, client: Browser, services: Services) -> None:
    await add_text(client, services, "lamps.txt", TEXT)
    await _visit(app, client, "What does the red lamp cost?", "Do you repair bicycles?", "Hello")
    report = await client.ok("GET", f"{client.desk}/report?days=7")
    now = report["now"]
    assert (now["questions"], now["answered"], now["unknown"], now["conversations"]) == (2, 1, 1, 3)
    assert len(report["days"]) == 7
    assert report["days"][-1]["answered"] == 1
    assert report["sources"][0]["n"] == 1
    home = await client.ok("GET", f"{client.desk}/home")
    assert home["todo"]["gaps"] == 1


async def test_the_public_api(app: FastAPI, client: Browser, services: Services) -> None:
    key = (await client.ok("POST", f"/api/ws/{client.ws}/keys", json={"name": "Till"}))["key"]
    async with browser(app, None) as program:
        auth = {"Authorization": f"Bearer {key}"}
        made = await program.ok("POST", "/api/v1/sources", files={"file": ("lamps.txt", TEXT.encode())}, headers=auth)
        await services.jobs.drain()
        assert (await program.ok("GET", f"/api/v1/sources/{made['no']}", headers=auth))["status"] == "ready"
        body: dict[str, Any] = {"question": "What does the red lamp cost?"}
        found = await program.ok("POST", "/api/v1/ask", json=body, headers=auth)
        assert found["known"] is True
        assert found["citations"][0]["quote"] == "The red lamp costs 45 euros."
        unknown = await program.ok("POST", "/api/v1/ask", json={"question": "Do you repair bicycles?"}, headers=auth)
        assert (unknown["known"], unknown["citations"]) == (False, [])
        assert (await program.post("/api/v1/ask", json=body)).status_code == 401
        listed = (await client.ok("GET", f"/api/ws/{client.ws}/keys"))[0]
        assert key not in json.dumps(listed)
        await client.ok("DELETE", f"/api/ws/{client.ws}/keys/{listed['id']}")
        assert (await program.post("/api/v1/ask", json=body, headers=auth)).status_code == 401


async def test_old_conversations_go_when_the_owner_says_so(app: FastAPI, client: Browser, services: Services) -> None:
    await _visit(app, client, "Hello", "Hi")
    await services.db.execute("UPDATE conversation SET last_message_at = now() - interval '31 days' WHERE no = 1")
    await timetable.old(services)
    assert await services.db.fetchval("SELECT count(*) FROM conversation") == 2  # nothing was chosen yet
    await client.ok("PATCH", f"/api/ws/{client.ws}", json={"retentionDays": 30})
    await timetable.old(services)
    assert await services.db.fetchval("SELECT array_agg(no) FROM conversation") == [2]


async def test_files_nobody_uses_are_removed(client: Browser, services: Services) -> None:
    no = await add_text(client, services, "lamps.txt", TEXT)
    await services.db.execute("UPDATE blob SET created_at = now() - interval '2 hours'")
    await timetable.unused_files(services)
    assert await services.db.fetchval("SELECT count(*) FROM blob") == 1
    await client.ok("DELETE", f"{client.desk}/sources/{no}")
    await timetable.unused_files(services)
    assert await services.db.fetchval("SELECT count(*) FROM blob") == 0
