"""The chat on another website, and the inbox on the other side."""

import asyncio
from collections.abc import AsyncIterator
from typing import Any

import pytest
from conftest import Browser, add_text, browser, events
from fastapi import FastAPI

from sanad.chat import in_hours
from sanad.services import Services

SHOP = "https://www.lamps.example"
TEXT = "The red lamp costs 45 euros. You can return a lamp within 30 days."


class Visitor:
    """A visitor of the website, with the token that the chat got."""

    def __init__(self, http: Browser, key: str) -> None:
        self.http, self.key, self.token, self.talk = http, key, "", ""

    @property
    def headers(self) -> dict[str, str]:
        return {"X-Sanad-Visitor": self.token} if self.token else {}

    def path(self, rest: str = "") -> str:
        return f"/api/w/{self.key}/conversations/{self.talk}{rest}"

    async def ask(self, question: str) -> list[tuple[str, Any]]:
        body = {"question": question, "conversation": self.talk or None, "page": f"{SHOP}/lamps?x=1#top"}
        got = events(await self.http.post(f"/api/w/{self.key}/ask", json=body, headers=self.headers))
        first = dict(got)["conversation"]
        self.talk, self.token = first["id"], first.get("visitor", self.token)
        return got

    async def get(self, rest: str = "") -> Any:
        return await self.http.get(self.path(rest), headers=self.headers)

    async def post(self, rest: str, body: Any) -> Any:
        return await self.http.post(self.path(rest), json=body, headers=self.headers)


@pytest.fixture
async def visitor(app: FastAPI, client: Browser, services: Services) -> AsyncIterator[Visitor]:
    await add_text(client, services, "lamps.txt", TEXT)
    async with browser(app, SHOP) as http:
        yield Visitor(http, client.key)


async def test_a_visitor_gets_an_answer_and_its_place(client: Browser, visitor: Visitor) -> None:
    got = await visitor.ask("What does the red lamp cost?")
    assert [name for name, _ in got][:2] == ["conversation", "message"]
    assert got[-1][0] == "done"
    answer = [data for name, data in got if name == "message"][-1]
    assert "45 euros" in answer["text"]
    assert "ms" not in answer  # nothing about the inside
    page = (await visitor.get(f"/messages/{answer['id']}/sources/0")).json()
    assert page["sentences"] == answer["citations"][0]["s"]
    assert (await visitor.get(f"/messages/{answer['id']}/sources/9")).status_code == 404

    talk = (await client.ok("GET", f"{client.desk}/conversations"))["items"][0]
    assert (talk["origin"], talk["pageUrl"]) == (SHOP, f"{SHOP}/lamps?x=1")
    assert talk["subject"] == "What does the red lamp cost?"


async def test_the_answer_is_stored_when_the_visitor_leaves(
    client: Browser, visitor: Visitor, services: Services
) -> None:
    async with visitor.http.stream(
        "POST", f"/api/w/{visitor.key}/ask", json={"question": "What does the red lamp cost?"}
    ):
        pass  # gone before the first word
    await services.finish()
    assert await services.db.fetchval("SELECT count(*) FROM message WHERE role = 'bot'") == 1


async def test_a_conversation_opens_only_for_its_visitor(app: FastAPI, client: Browser, visitor: Visitor) -> None:
    await visitor.ask("What does the red lamp cost?")
    async with browser(app, SHOP) as http:
        other = Visitor(http, client.key)
        await other.ask("Hello")
        other.talk = visitor.talk
        assert (await other.get()).status_code == 404
        assert (await other.post("/person", {})).status_code == 404
        other.token = ""
        assert (await other.get()).status_code == 404
    assert (await visitor.get()).status_code == 200


async def test_closed_sources_stay_closed(client: Browser, visitor: Visitor) -> None:
    no = (await client.ok("GET", f"{client.desk}/sources"))[0]["no"]
    await client.ok("PATCH", f"{client.desk}/sources/{no}", json={"openToVisitors": False})
    answer = [d for n, d in await visitor.ask("What does the red lamp cost?") if n == "message"][-1]
    assert answer["outcome"] == "answered"
    assert answer["citations"][0]["title"] == ""
    assert (await visitor.get(f"/messages/{answer['id']}/sources/0")).status_code == 403


async def test_only_on_websites_of_the_list(app: FastAPI, client: Browser, visitor: Visitor) -> None:
    await client.ok("PATCH", client.desk, json={"allowedSites": ["https://lamps.example/", "*.lamps.example"]})
    good = await visitor.http.get(f"/api/w/{client.key}/config")
    assert good.status_code == 200
    assert good.headers["access-control-allow-origin"] == "*"
    async with browser(app, "https://copycat.example") as other:
        bad = await other.get(f"/api/w/{client.key}/config")
        assert bad.status_code == 403
        assert "copycat.example" in bad.json()["error"]["message"]
        assert (await other.post(f"/api/w/{client.key}/ask", json={"question": "hi"})).status_code == 403
    sites = {s["origin"]: s["allowed"] for s in (await client.ok("GET", client.desk))["sites"]}
    assert sites == {SHOP: True, "https://copycat.example": False}


async def test_switched_off_and_internal_bots(client: Browser, visitor: Visitor) -> None:
    await client.ok("PATCH", client.desk, json={"enabled": False})
    assert (await visitor.http.get(f"/api/w/{client.key}/config")).json()["error"]["code"] == "SWITCHED_OFF"
    await client.ok("PUT", f"/api/ws/{client.ws}/plan", json={"plan": "team"})
    made = await client.ok("POST", f"/api/ws/{client.ws}/bots", json={"name": "Staff", "purpose": "internal"})
    key = (await client.ok("GET", f"/api/ws/{client.ws}/bots/{made['id']}"))["key"]
    assert (await visitor.http.get(f"/api/w/{key}/config")).status_code == 404


async def test_preflight(client: Browser) -> None:
    response = await client.options(f"/api/w/{client.key}/ask")
    assert response.status_code == 204
    assert "X-Sanad-Visitor" in response.headers["access-control-allow-headers"]


async def test_a_person_takes_over(client: Browser, visitor: Visitor) -> None:
    await visitor.ask("What does the red lamp cost?")
    called = [d for n, d in await visitor.ask("Can I talk to a person?") if n == "message"][-1]
    assert called["outcome"] == "handoff"
    assert called["parts"][0]["ask"] == "email"  # nobody is there, so it asks for an address
    assert (await visitor.post("/person", {"email": "no address"})).status_code == 422
    await visitor.post("/person", {"name": "Vera", "email": "vera@mail.example"})

    inbox = await client.ok("GET", f"{client.desk}/conversations?show=waiting")
    assert inbox["items"][0]["email"] == "vera@mail.example"
    talk = f"{client.desk}/conversations/{visitor.talk}"
    await client.ok("POST", f"{talk}/messages", json={"text": "Call her back", "note": True})
    await client.ok("POST", f"{talk}/messages", json={"text": "Hello Vera, this is Olivia."})
    seen = (await visitor.get()).json()
    assert seen["status"] == "person"
    assert seen["messages"][-1]["text"] == "Hello Vera, this is Olivia."
    assert "Call her back" not in str(seen)  # a note is for the team

    got = await visitor.ask("Thank you")
    assert [d["role"] for n, d in got if n == "message"] == ["visitor"]  # the bot is silent
    await client.ok("POST", f"{talk}/status", json={"status": "bot"})
    got = await visitor.ask("What does the red lamp cost?")
    assert [d["role"] for n, d in got if n == "message"] == ["visitor", "bot"]


async def test_messages_arrive_live(client: Browser, visitor: Visitor, services: Services) -> None:
    await visitor.ask("What does the red lamp cost?")
    heard: asyncio.Queue[Any] = asyncio.Queue()

    async def listen() -> None:
        async with services.hub.subscribe(visitor.talk) as queue:
            heard.put_nowait("ready")
            while True:
                heard.put_nowait(await queue.get())

    task = asyncio.create_task(listen())
    assert await asyncio.wait_for(heard.get(), 5) == "ready"
    await client.ok("POST", f"{client.desk}/conversations/{visitor.talk}/messages", json={"text": "Hello"})
    roles = []
    while "person" not in roles:
        event = await asyncio.wait_for(heard.get(), 5)
        if event["type"] == "message":
            roles.append(event["role"])
    task.cancel()


async def test_ratings(client: Browser, visitor: Visitor) -> None:
    answer = [d for n, d in await visitor.ask("What does the red lamp cost?") if n == "message"][-1]
    assert (
        await visitor.post(f"/messages/{answer['id']}/rate", {"rating": -1, "note": "too short"})
    ).status_code == 200
    bad = await client.ok("GET", f"{client.desk}/conversations?show=bad")
    assert bad["items"][0]["rating"] == -1
    await visitor.post(f"/messages/{answer['id']}/rate", {"rating": 0})
    assert (await client.ok("GET", f"{client.desk}/conversations?show=bad"))["items"] == []


async def test_forgetting_a_visitor(client: Browser, visitor: Visitor, services: Services) -> None:
    await visitor.ask("Do you repair bicycles?")
    await client.ok("DELETE", f"{client.desk}/conversations/{visitor.talk}")
    assert (await visitor.get()).status_code == 404
    for table in ("conversation", "message", "gap_question"):
        assert await services.db.fetchval(f"SELECT count(*) FROM {table}") == 0


async def test_exported_cells_are_not_formulas(client: Browser, visitor: Visitor) -> None:
    await visitor.ask("=HYPERLINK(1) what does the red lamp cost?")
    text = (await client.get(f"{client.desk}/conversations.csv")).text
    assert "'=HYPERLINK(1)" in text


def test_hours() -> None:
    from datetime import datetime

    hours = {"days": [0, 1, 2, 3, 4], "from": "09:00", "to": "18:00"}
    assert in_hours(hours, datetime(2026, 12, 21, 9, 0))  # a Monday
    assert not in_hours(hours, datetime(2026, 12, 21, 18, 0))
    assert not in_hours(hours, datetime(2026, 12, 20, 12, 0))
