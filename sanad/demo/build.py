"""Build the knowledge of the demo company from `demo/files` and its website.

Kuruvi Fibre is made up. Its website is part of the web app (`public/kuruvi`), and a small server on this
machine serves it while the crawler reads it like any other website.
"""

import functools
import json
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from uuid import UUID

from sanad import knowledge
from sanad.core.config import ROOT
from sanad.core.db import Row
from sanad.services import Services

FILES = ROOT / "demo" / "files"
SITE = ROOT.parent / "sanad-web" / "public"
CUSTOMER_FILES = (
    "plans-and-prices.pdf", "router-guide.pdf", "terms-of-service.pdf", "refunds-and-cancellation.docx",
    "pudhiya-inaippu.docx", "moving-house.md", "service-areas.csv",
)  # fmt: skip
STAFF_FILES = ("staff-handbook.pdf", "holidays-2027.csv")


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the name of the base class
        return


@contextmanager
def served(folder: Path) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), functools.partial(_Quiet, directory=str(folder)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield f"http://localhost:{server.server_address[1]}"
    finally:
        server.shutdown()


async def add_customer_sources(app: Services, bot: Row, *, site: Path = SITE, by: UUID | None = None) -> str:
    """Files, website and written answers of the customer bot. Returns the address the website was read from."""
    for name in CUSTOMER_FILES:
        await knowledge.add_file(app, bot, name, (FILES / name).read_bytes(), by)
    written = json.loads((ROOT / "demo" / "src" / "questions-and-answers.json").read_text(encoding="utf-8"))
    async with app.db.transaction() as conn:
        for item in written:
            await knowledge.write_answer(conn, bot, item["q"], item["a"], by)
    with served(site) as address:
        await knowledge.add_site(app, bot, f"{address}/kuruvi/index.html", by, 7)
        await app.jobs.drain()
    return address


async def add_staff_sources(app: Services, bot: Row, *, by: UUID | None = None) -> None:
    for name in STAFF_FILES:
        await knowledge.add_file(app, bot, name, (FILES / name).read_bytes(), by)
    await app.jobs.drain()
