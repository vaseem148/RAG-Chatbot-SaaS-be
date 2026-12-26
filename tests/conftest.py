"""One PostgreSQL server for the whole run, one database per worker, empty tables per test."""

import json
import os
import shutil
import tempfile
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from fakes import WordModels, network
from fastapi import FastAPI

from sanad.core.config import Settings
from sanad.main import create_app
from sanad.services import Services

WEB = "http://localhost:3021"


@pytest.fixture(scope="session")
def database_url() -> Iterator[str]:
    given = os.environ.get("TEST_DATABASE_URL")
    if given:
        yield given
        return
    from pgserver.postgres_server import get_server

    folder = Path(tempfile.mkdtemp(prefix="sanad-test-"))
    server = get_server(folder, cleanup_mode="delete")
    try:
        yield server.get_uri("postgres")
    finally:
        server.cleanup()
        shutil.rmtree(folder, ignore_errors=True)


@pytest.fixture(scope="session")
def pages() -> dict[str, tuple[int, str, str]]:
    """The websites that exist in the tests."""
    return {}


async def somewhere(host: str, port: int) -> list[str]:
    return ["203.0.113.7"]


@pytest.fixture(scope="session")
def requests() -> list[httpx.Request]:
    return []


@pytest.fixture(scope="session")
async def app(
    database_url: str, pages: dict[str, tuple[int, str, str]], requests: list[httpx.Request]
) -> AsyncIterator[FastAPI]:
    settings = Settings(
        env="test", database_url=database_url, run_jobs=False, rate_limit_enabled=False, argon2_memory_kib=64,
        argon2_time_cost=1, ai="off", demo_enabled=False, log_level="ERROR", allow_private_urls=True, _env_file=None,
    )  # fmt: skip
    application = create_app(settings, models=WordModels(), transport=network(pages, requests), resolver=somewhere)
    async with application.router.lifespan_context(application):
        yield application


@pytest.fixture
def services(app: FastAPI) -> Services:
    found: Services = app.state.services
    return found


@pytest.fixture(autouse=True)
async def empty(request: pytest.FixtureRequest) -> None:
    if (
        "app" not in request.fixturenames
        and "services" not in request.fixturenames
        and "client" not in request.fixturenames
    ):
        return
    services: Services = request.getfixturevalue("services")
    await services.db.execute("TRUNCATE account, workspace, blob, job, session, setting RESTART IDENTITY CASCADE")
    request.getfixturevalue("pages").clear()
    request.getfixturevalue("requests").clear()


class Browser(httpx.AsyncClient):
    """A client with a cookie jar that behaves like the web app."""

    ws: str
    bot: str
    key: str

    async def ok(self, method: str, path: str, **more: Any) -> Any:
        response = await self.request(method, path, **more)
        assert response.status_code < 400, f"{method} {path}: {response.status_code} {response.text}"
        return response.json()

    @property
    def desk(self) -> str:
        return f"/api/ws/{self.ws}/bots/{self.bot}"


def browser(app: FastAPI, origin: str | None = WEB) -> Browser:
    headers = {"origin": origin} if origin else {}
    return Browser(transport=httpx.ASGITransport(app=app), base_url="http://test", headers=headers, timeout=30)


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[Browser]:
    """Signed in as the owner of a new workspace with one bot."""
    async with browser(app) as b:
        await join(b, "owner@shop.example")
        yield b


async def join(b: Browser, email: str, company: str = "Corner Shop") -> None:
    body = {"name": "Olivia Owner", "email": email, "password": "correct horse", "company": company}
    b.ws = (await b.ok("POST", "/api/auth/sign-up", json=body))["workspace"]
    first = (await b.ok("GET", f"/api/ws/{b.ws}"))["bots"][0]
    b.bot, b.key = first["id"], first["key"]


def events(response: httpx.Response) -> list[tuple[str, Any]]:
    """The events of a finished stream."""
    assert response.status_code == 200, response.text
    out = []
    for block in response.text.split("\n\n"):
        fields = dict(line.split(": ", 1) for line in block.split("\n") if ": " in line and not line.startswith(":"))
        if "event" in fields:
            out.append((fields["event"], json.loads(fields["data"])))
    return out


async def ask(b: Browser, question: str, **more: Any) -> dict[str, Any]:
    """Ask in the playground and return the stored answer."""
    response = await b.post(f"{b.desk}/ask", json={"question": question, **more})
    messages = [data for name, data in events(response) if name == "message"]
    assert messages, response.text
    return messages[-1]


async def add_text(b: Browser, services: Services, name: str, text: str) -> int:
    """Upload a file and wait until it has been read."""
    made = await b.ok("POST", f"{b.desk}/sources", files={"file": (name, text.encode())})
    await services.jobs.drain()
    return int(made["no"])
