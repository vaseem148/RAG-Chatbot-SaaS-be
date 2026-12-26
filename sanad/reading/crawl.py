"""Read a whole website: the pages under the address that the owner typed in.

It starts with the sitemap when there is one, follows links inside the same folder, asks robots.txt,
and never loads more than a few pages at once.
"""

import asyncio
import hashlib
import re
from collections import Counter
from collections.abc import Awaitable, Callable
from urllib.parse import urljoin, urlsplit
from urllib.robotparser import RobotFileParser

from sanad.core.errors import AppError
from sanad.core.fetch import Fetched, Fetcher
from sanad.reading import web
from sanad.reading.document import CannotRead, Document, Page

AT_ONCE = 4
NOT_PAGES = re.compile(
    r"\.(?:pdf|docx?|xlsx?|pptx?|zip|gz|rar|7z|exe|dmg|apk|png|jpe?g|gif|webp|svg|ico|mp[34]|webm|avi|mov|wav|css|js|"
    r"json|xml|rss|atom|woff2?|ttf|ics)$",
    re.I,
)
Progress = Callable[[int, int], Awaitable[None]]


async def read_site(start: str, fetcher: Fetcher, *, limit: int, progress: Progress | None = None) -> Document:
    first = await _get(fetcher, start)
    if first is None:
        raise CannotRead("This address is not a web page.")
    base = web.tidy_url(first.url)
    parts = urlsplit(base)
    root = f"{parts.scheme}://{parts.netloc}"
    folder = parts.path if parts.path.endswith("/") else parts.path.rsplit("/", 1)[0] + "/"
    robots = await _robots(fetcher, root)
    if not robots.can_fetch("SanadBot", base):
        raise CannotRead("The robots.txt of this website asks programs like Sanad to stay away.")

    def wanted(url: str) -> bool:
        p = urlsplit(url)
        return (
            f"{p.scheme}://{p.netloc}" == root and p.path.startswith(folder) and not NOT_PAGES.search(p.path)
            and robots.can_fetch("SanadBot", url)
        )  # fmt: skip

    found = [base]
    known = {base}

    def add(url: str) -> None:
        url = web.tidy_url(url)
        if url not in known and len(known) < limit * 5 and wanted(url):
            known.add(url)
            found.append(url)

    pages: dict[str, Page] = {}
    names: Counter[str] = Counter()  # parts of the <title>; the one on every page is the name of the website
    contents: set[str] = set()
    ready: dict[str, Fetched | None] = {base: first}
    for url in await _sitemap(fetcher, robots, root):
        add(url)
    done = 0
    while done < len(found) and len(pages) < limit:
        batch = found[done : done + min(AT_ONCE, limit - len(pages))]
        done += len(batch)
        loaded = await asyncio.gather(*(_load(fetcher, u, ready) for u in batch))
        for answer in loaded:
            if answer is None or not wanted(web.tidy_url(answer.url)):
                continue
            result = await asyncio.to_thread(_read_page, answer)
            if result is None:
                continue
            page, links, address, title_parts = result
            for link in links:
                add(link)
            digest = hashlib.sha256("\n".join(b.text for b in page.blocks).encode()).hexdigest()
            if digest in contents or address in pages:  # the same page under a second address
                continue
            contents.add(digest)
            names.update(title_parts)
            page.url = address
            pages[address] = page
        if progress is not None:
            await progress(len(pages), min(limit, len(found)))
    kept = web.without_repeats(list(pages.values()))
    if not kept:
        raise CannotRead(
            "No text was found on this website. Pages that only appear with JavaScript cannot be read yet."
        )
    notes = [f"The website has more pages. The first {limit} were read."] if done < len(found) else []
    name, often = names.most_common(1)[0] if names else ("", 0)
    title = name if often >= max(2, 0.6 * len(pages)) else parts.netloc
    for page in kept:
        if page.url in (base, root + "/"):  # its headline is a slogan more often than a name
            page.title = title
    return Document(title, kept, notes)


async def _get(fetcher: Fetcher, url: str) -> Fetched | None:
    answer = await fetcher.fetch(url)
    if answer.status >= 400:
        raise CannotRead(f"The website answered with an error ({answer.status}).")
    return answer if answer.content_type in ("text/html", "application/xhtml+xml", "") else None


async def _load(fetcher: Fetcher, url: str, ready: dict[str, Fetched | None]) -> Fetched | None:
    if url in ready:
        return ready[url]
    try:
        return await _get(fetcher, url)
    except (AppError, CannotRead):  # one broken link does not stop the rest
        return None


def _read_page(answer: Fetched) -> tuple[Page, list[str], str, set[str]] | None:
    charset = re.search(r"charset=([\w-]+)", answer.headers.get("content-type", ""), re.I)
    try:
        tree = web.parse(answer.body, charset[1] if charset else None)
    except (CannotRead, LookupError):
        return None
    robots = " ".join(tree.xpath("//meta[translate(@name,'ROBTS','robts')='robots']/@content")).lower()
    links = [] if "nofollow" in robots else list(web.links_of(tree, answer.url))
    canonical = tree.xpath("//link[@rel='canonical']/@href")
    address = web.tidy_url(urljoin(answer.url, canonical[0])) if canonical else web.tidy_url(answer.url)
    if urlsplit(address).netloc != urlsplit(answer.url).netloc.lower():
        address = web.tidy_url(answer.url)
    blocks = [] if "noindex" in robots else web.blocks_of(web.main_part(tree))
    return Page(blocks, title=web.page_title(tree) or address), links, address, web.title_parts(tree)


async def _robots(fetcher: Fetcher, root: str) -> RobotFileParser:
    parser = RobotFileParser()
    try:
        answer = await fetcher.fetch(f"{root}/robots.txt", max_bytes=500_000, timeout=8)
        text = (
            answer.body.decode("utf-8", "ignore") if answer.status == 200 and answer.content_type != "text/html" else ""
        )
    except AppError:
        text = ""
    parser.parse(text.splitlines())
    return parser


async def _sitemap(fetcher: Fetcher, robots: RobotFileParser, root: str) -> list[str]:
    places = (robots.site_maps() or [f"{root}/sitemap.xml"])[:3]
    out: list[str] = []
    for place in places:
        try:
            answer = await fetcher.fetch(place, timeout=8)
        except AppError:
            continue
        if answer.status != 200 or b"<loc>" not in answer.body:
            continue
        found = re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", answer.body.decode("utf-8", "ignore"))
        nested = [u for u in found if u.endswith(".xml")][:5]
        out += [u.replace("&amp;", "&") for u in found if not u.endswith(".xml")]
        for url in nested:
            try:
                inner = await fetcher.fetch(url, timeout=8)
            except AppError:
                continue
            out += re.findall(r"<loc>\s*([^<\s]+)\s*</loc>", inner.body.decode("utf-8", "ignore"))
    return out
