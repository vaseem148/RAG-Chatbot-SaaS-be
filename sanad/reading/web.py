"""Read web pages (and Markdown, which becomes a web page first).

The menu, the footer and the cookie notice are not knowledge. What repeats on most pages of a website
is dropped by `without_repeats`.
"""

import re
from collections import Counter
from collections.abc import Iterator
from itertools import count
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlsplit, urlunsplit

import lxml.html
from lxml import etree

from sanad.engine.text import clean
from sanad.reading.document import Block, CannotRead, Document, Page, row_block

_SKIP = frozenset(
    [
        "script",
        "style",
        "noscript",
        "template",
        "svg",
        "canvas",
        "iframe",
        "object",
        "embed",
        "form",
        "button",
        "input",
        "select",
        "textarea",
        "nav",
        "footer",
        "aside",
        "dialog",
        "audio",
        "video",
        "picture",
        "img",
        "map",
    ]
)
_BLOCK = frozenset(
    [
        "address",
        "article",
        "blockquote",
        "center",
        "dd",
        "details",
        "dialog",
        "div",
        "dl",
        "dt",
        "fieldset",
        "figcaption",
        "figure",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "hr",
        "li",
        "main",
        "ol",
        "p",
        "pre",
        "section",
        "summary",
        "table",
        "tbody",
        "td",
        "tfoot",
        "th",
        "thead",
        "tr",
        "ul",
        "body",
    ]
)
_NOISE = re.compile(r"cookie|consent|breadcrumb|share|social|newsletter|skip-link|sidebar|pagination|related", re.I)


def parse(data: bytes | str, encoding: str | None = None) -> Any:
    if isinstance(data, bytes):
        parser = lxml.html.HTMLParser(encoding=encoding or _guess_encoding(data))
    else:
        parser = lxml.html.HTMLParser(encoding="utf-8")
        data = data.encode("utf-8", "ignore")
    if not data.strip():
        raise CannotRead("This page is empty.")
    try:
        return lxml.html.document_fromstring(data, parser=parser)
    except (etree.ParserError, etree.XMLSyntaxError, ValueError) as exc:
        raise CannotRead("This page contains no readable HTML.") from exc


def _guess_encoding(data: bytes) -> str:
    if data.startswith(b"\xef\xbb\xbf"):
        return "utf-8"
    named = re.search(rb"""charset\s*=\s*["']?([\w-]+)""", data[:4096], re.I)
    if named:
        try:
            data[:200].decode(named[1].decode(), "ignore")
            return named[1].decode()
        except LookupError:
            pass
    try:
        data.decode("utf-8")
        return "utf-8"
    except UnicodeDecodeError:
        return "cp1252"


def _hidden(node: Any) -> bool:
    style = (node.get("style") or "").replace(" ", "").lower()
    return node.get("hidden") is not None or node.get("aria-hidden") == "true" or "display:none" in style


def main_part(tree: Any) -> Any:
    """<main>, or the only <article>, or the body."""
    for path in ("//main", "//*[@role='main']", "//article"):
        found = [n for n in tree.xpath(path) if not _hidden(n)]
        if len(found) == 1 and len((found[0].text_content() or "").strip()) > 60:
            return found[0]
    body = tree.find("body")
    return body if body is not None else tree


def page_title(tree: Any) -> str:
    heading = tree.xpath("(//main//h1 | //h1)[1]")
    if heading:
        text = clean(heading[0].text_content()).replace("\n", " ")
        if text:
            return text
    return next(iter(_title_parts(tree)), "")


def title_parts(tree: Any) -> set[str]:
    """`Pay your bill | Kuruvi Fibre` -> both parts, and the name the website gives itself."""
    named = tree.xpath("//meta[@property='og:site_name']/@content")
    return {*_title_parts(tree), *(clean(n) for n in named if n.strip())}


def _title_parts(tree: Any) -> list[str]:
    title = clean(tree.findtext(".//title") or "").replace("\n", " ")
    return [p for p in re.split(r"\s+[|–—·»-]\s+", title) if p]


def blocks_of(root: Any) -> list[Block]:
    groups = count(1)
    out: list[Block] = []
    text: list[str] = []

    def flush(kind: str = "p", **more: Any) -> None:
        said = clean("".join(text))
        text.clear()
        if not said:
            return
        if kind == "h":
            out.append(Block("h", said.replace("\n", " "), **more))
        elif kind == "li":
            out.append(Block("li", said.replace("\n", " "), **more))
        else:
            out.extend(Block("p", part.strip()) for part in re.split(r"\n{2,}", said) if part.strip())

    def walk(node: Any, item: dict[str, Any] | None = None) -> None:
        tag = node.tag if isinstance(node.tag, str) else ""
        if not tag or tag in _SKIP or _hidden(node) or (node is not root and _is_noise(node, tag)):
            return
        if tag == "br":
            text.append("\n")
            return
        if re.fullmatch(r"h[1-6]", tag):
            flush(**_as(item))
            text.append(node.text_content())
            flush("h", level=int(tag[1]))
            return
        if tag in ("ul", "ol") and any(child.tag == "li" for child in node):
            flush(**_as(item))
            level = (item["level"] + 1) if item else 1
            group = item["group"] if item else next(groups)
            number = int(node.get("start") or 1) if (node.get("start") or "1").isdigit() else 1
            for child in node:
                if child.tag == "li":
                    mark = f"{number}." if tag == "ol" else ""
                    inner = {"level": level, "group": group, "number": mark}
                    walk_children(child, inner)
                    flush(**_as(inner))
                    number += 1
            return
        if tag == "table" and _is_data(node):
            flush(**_as(item))
            out.extend(_table(node, next(groups)))
            return
        if tag == "dl":
            flush(**_as(item))
            group, term = next(groups), ""
            for child in node.iter("dt", "dd"):
                said = clean(child.text_content()).replace("\n", " ")
                if child.tag == "dt":
                    term = said
                elif said:
                    out.append(Block("li", f"{term}: {said}" if term else said, level=1, group=group))
            return
        if tag == "pre":
            flush(**_as(item))
            text.append(node.text_content())
            flush()
            return
        block = tag in _BLOCK
        if block and node is not root:
            flush(**_as(item))
        walk_children(node, item)
        if block:
            flush(**_as(item))

    def walk_children(node: Any, item: dict[str, Any] | None) -> None:
        if node.text:
            text.append(re.sub(r"\s+", " ", node.text))
        for child in node:
            walk(child, item)
            if child.tail:
                text.append(re.sub(r"\s+", " ", child.tail))

    walk(root)
    flush()
    return out


def _as(item: dict[str, Any] | None) -> dict[str, Any]:
    return {"kind": "li", **item} if item else {"kind": "p"}


def _is_noise(node: Any, tag: str) -> bool:
    if tag == "header" and node.xpath(".//nav"):
        return True
    if node.get("role") in ("navigation", "banner", "contentinfo", "search", "dialog", "alert"):
        return True
    name = f"{node.get('class') or ''} {node.get('id') or ''}"
    if _NOISE.search(name):
        words = len((node.text_content() or "").split())
        linked = sum(len((a.text_content() or "").split()) for a in node.iter("a"))
        return words < 80 or linked > 0.5 * words
    # A block that is nothing but links is a menu; "Help / Bills" above the headline is a path.
    if tag in ("div", "ul", "ol", "section", "p"):
        links = [a for a in node.iter("a") if (a.text_content() or "").strip()]
        words = len((node.text_content() or "").split())
        if len(links) >= 4:
            return sum(len((a.text_content() or "").split()) for a in links) > 0.8 * words
        if links and words <= 9 and tag == "p" and not node.xpath("preceding::h1 | preceding::h2"):
            return bool(re.search(r"\s[/›»>]\s", f" {node.text_content()} "))
    return False


def _is_data(table: Any) -> bool:
    rows = table.xpath("./tr | ./thead/tr | ./tbody/tr | ./tfoot/tr")
    if len(rows) < 2 or table.xpath(".//table"):
        return False
    return max(len(r.xpath("./td | ./th")) for r in rows) >= 2


def _table(table: Any, group: int) -> list[Block]:
    grid: list[tuple[list[str], bool]] = []
    for row in table.xpath("./thead/tr | ./tr | ./tbody/tr | ./tfoot/tr"):
        cells: list[str] = []
        found = row.xpath("./td | ./th")
        for cell in found:
            span = cell.get("colspan") or "1"
            cells += [clean(cell.text_content()).replace("\n", " ")] * (min(int(span), 20) if span.isdigit() else 1)
        if cells:
            grid.append((cells, all(c.tag == "th" for c in found)))
    return table_blocks([c for c, _ in grid], group, header=grid[0][1] if grid else False)


def table_blocks(grid: list[list[str]], group: int, *, header: bool | None = None) -> list[Block]:
    """Rows as "Header: value". Without a marked header, a first row without numbers is taken for one."""
    grid = [row for row in grid if any(c.strip() for c in row)]
    if not grid:
        return []
    if header is None or (header is False and len(grid) > 2):
        first, rest = grid[0], grid[1:]
        header = all(first) and not any(re.search(r"\d", c) for c in first) and len(set(first)) == len(first)
        header = header and any(any(re.search(r"\d", c) for c in row) for row in rest)
    names = grid[0] if header else [""] * max(len(r) for r in grid)
    out = []
    for row in grid[1:] if header else grid:
        padded = [*row, *[""] * (len(names) - len(row))]
        block = row_block(list(zip([*names, *[""] * (len(padded) - len(names))], padded, strict=True)), group)
        if block is not None:
            out.append(block)
    return out


def read_html(path: Path, *, title: str = "") -> Document:
    tree = parse(path.read_bytes())
    blocks = blocks_of(main_part(tree))
    if not blocks:
        raise CannotRead("This page contains no text.")
    name = page_title(tree) or title or path.stem
    return Document(name, [Page(blocks, title=name)])


def read_markdown(path: Path, *, title: str = "") -> Document:
    from markdown_it import MarkdownIt

    from sanad.reading.plain import decode

    source = re.sub(r"\A---\n.*?\n---\n", "", decode(path.read_bytes()), flags=re.S)
    html = MarkdownIt("commonmark", {"html": False}).enable("table").render(source)
    tree = parse(f"<html><body>{html}</body></html>")
    blocks = blocks_of(tree.find("body"))
    if not blocks:
        raise CannotRead("This file contains no text.")
    first = next((b.text for b in blocks if b.kind == "h"), "")
    return Document(first or title or path.stem, [Page(blocks, title=first)])


# --- Websites ------------------------------------------------------------------------------------


def links_of(tree: Any, base: str) -> Iterator[str]:
    for node in tree.iter("a", "area"):
        href = (node.get("href") or "").strip()
        if href and "nofollow" not in (node.get("rel") or ""):
            yield urljoin(base, href)


def tidy_url(url: str) -> str:
    """The same page has one address: no fragment, no tracking parameters, no index.html."""
    parts = urlsplit(url)
    query = "&".join(
        q for q in parts.query.split("&")
        if q and not re.match(r"utm_|fbclid|gclid|mc_|ref=|sessionid|sid=", q, re.I)
    )  # fmt: skip
    path = re.sub(r"/index\.html?$", "/", parts.path) or "/"
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, query, ""))


def without_repeats(pages: list[Page]) -> list[Page]:
    """Drop blocks that stand on most pages: "Call us", "Was this helpful?", the address of the company."""
    if len(pages) < 4:
        return pages
    seen = Counter(text for p in pages for text in {b.text for b in p.blocks})
    limit = max(3, 0.5 * len(pages))
    for page in pages:
        page.blocks = [b for b in page.blocks if seen[b.text] < limit]
    return [p for p in pages if any(b.kind != "h" for b in p.blocks)]
