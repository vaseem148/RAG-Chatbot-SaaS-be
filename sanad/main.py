"""The application: puts the parts together and takes them apart again.

Start: database (a real PostgreSQL on this machine when no address is given), migrations, the demo
template, the listener for live events, the models, the jobs. The port opens before the models are
there, and /api/health says how far they are.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

import httpx
import structlog
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, Response

from sanad import timetable
from sanad.core.config import Settings, get_settings
from sanad.core.db import Database, migrate, resolve_database_url
from sanad.core.errors import AppError, error_body, install_error_handlers
from sanad.core.events import EventHub
from sanad.core.fetch import Fetcher, Resolver, system_resolver
from sanad.core.jobs import JobRunner
from sanad.core.logging import RequestLog, configure_logging
from sanad.core.ratelimit import RateLimiter
from sanad.demo import clone
from sanad.engine.claude import Claude
from sanad.engine.models import LocalModels, Models
from sanad.routes import accounts, bots, inbox, review, sources, v1, widget, workspaces
from sanad.routes.deps import check_origin
from sanad.services import Services

log = structlog.get_logger("app")

DESCRIPTION = """
Sanad answers questions from the documents of a company, shows the sentence each answer comes from, and
says "I don't know" when it is not written anywhere.

* **/api/v1** is for your own programs: a key from Setup goes into `Authorization: Bearer ...`.
* **/api/w** is what the chat on a website uses.
* Everything else belongs to the web app and needs its cookie.
* Errors always look like `{"error": {"code", "message", "details"}}`.
"""


def create_app(
    settings: Settings | None = None,
    *,
    models: Models | None = None,
    claude: Claude | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    resolver: Resolver = system_resolver,
) -> FastAPI:
    """The tests bring their own models, a stand-in for Claude and a network of their own."""
    settings = settings or get_settings()
    configure_logging(settings.log_level, json=settings.json_logs)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        url = await asyncio.to_thread(resolve_database_url, settings)
        await migrate(url)
        db = Database(url, settings.db_pool_size)
        await db.open()
        engine = models or LocalModels(settings.models_dir, settings.threads)
        state = Services(
            settings, db, engine, claude or Claude(settings), EventHub(url), JobRunner(db),
            Fetcher(private=settings.private_urls, transport=transport, resolver=resolver), RateLimiter(enabled=settings.rate_limit_enabled),
        )  # fmt: skip
        app.state.services = state
        timetable.register(state)
        if settings.demo_enabled:
            await clone.load(db, settings.web_url)
        await state.hub.start()

        async def warm_up() -> None:
            try:
                await engine.prepare()
            except Exception:
                log.exception("models_failed")
            if settings.run_jobs:
                await state.jobs.start()

        warming = asyncio.create_task(warm_up())
        log.info("started", env=settings.env, claude=state.claude.on, live=state.hub.listening)
        try:
            yield
        finally:
            warming.cancel()
            await asyncio.gather(warming, return_exceptions=True)
            await state.finish()
            await state.jobs.stop()
            await state.hub.stop()
            await state.claude.close()
            if isinstance(engine, LocalModels):
                engine.close()
            await db.close()

    app = FastAPI(
        title="Sanad API", version=settings.app_version, description=DESCRIPTION,
        docs_url="/api/docs", redoc_url=None, openapi_url="/api/openapi.json", lifespan=lifespan,
    )  # fmt: skip
    install_error_handlers(app)

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        path = request.url.path
        if path.startswith("/api/w/"):
            # The chat runs on websites we do not know. It uses no cookies, so any origin may call.
            if request.method == "OPTIONS":
                return Response(status_code=204, headers=_open(preflight=True))
            response = await call_next(request)
            response.headers.update(_open())
            return response
        if request.method not in ("GET", "HEAD", "OPTIONS") and not path.startswith("/api/v1/"):
            try:
                check_origin(request, settings)
            except AppError as exc:
                return JSONResponse(error_body(exc.code, exc.message), exc.status)
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        return response

    app.add_middleware(RequestLog)

    api = APIRouter(prefix="/api")
    for part in (accounts, workspaces, bots, sources, inbox, review, widget, v1):
        api.include_router(part.router)

    @api.get("/health", tags=["operations"])
    async def health() -> JSONResponse:
        state: Services = app.state.services
        body: dict[str, Any] = {"status": "ok", "version": settings.app_version}
        try:
            body["waiting"] = await state.db.fetchval(
                "SELECT count(*) FROM job WHERE status = 'queued' AND run_at <= now()"
            )
            body["database"] = "ok"
        except Exception as exc:  # noqa: BLE001 - any reason means that we are down
            return JSONResponse(body | {"status": "down", "database": type(exc).__name__}, 503)
        body |= {
            "models": "ready" if state.models.ready else "loading",
            "live": state.hub.listening,
            "claude": state.claude.on,
        }
        return JSONResponse(body)

    app.include_router(api)
    return app


def _open(*, preflight: bool = False) -> dict[str, str]:
    headers = {"Access-Control-Allow-Origin": "*", "Access-Control-Expose-Headers": "Retry-After"}
    if preflight:
        headers |= {
            "Access-Control-Allow-Methods": "GET, POST", "Access-Control-Allow-Headers": "Content-Type, X-Sanad-Visitor",
            "Access-Control-Max-Age": "86400",
        }  # fmt: skip
    return headers
