"""Read plain text, spreadsheets and Word files."""

import csv
import io
import re
import zipfile
from pathlib import Path
from typing import Any

from lxml import etree

from sanad.engine.text import clean
from sanad.reading.document import Block, CannotRead, Document, Page
from sanad.reading.web import table_blocks

MAX_ROWS = 5_000
MAX_UNPACKED = 150_000_000  # a small zip file can unfold to gigabytes


def decode(data: bytes) -> str:
    if data[:2] in (b"\xff\xfe", b"\xfe\xff"):
        return data.decode("utf-16", "replace").replace("\r\n", "\n")
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            return data.decode(encoding).replace("\r\n", "\n").replace("\r", "\n")
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1").replace("\r\n", "\n")


def read_text(path: Path, *, title: str = "") -> Document:
    data = path.read_bytes()
    if b"\x00" in data[:4000] and data[:2] not in (b"\xff\xfe", b"\xfe\xff"):
        raise CannotRead("This file is not a text file.")
    blocks: list[Block] = []
    group = 0
    for part in re.split(r"\n\s*\n", decode(data)):
        lines = [ln.rstrip() for ln in part.split("\n") if ln.strip()]
        if len(lines) >= 2 and re.fullmatch(r"[=\-~*]{3,}", lines[1].strip()):  # underlined headline
            blocks.append(Block("h", clean(lines[0]), level=1 if "=" in lines[1] else 2))
            lines = lines[2:]
        if not lines:
            continue
        items = [re.match(r"\s*(?:([-*•])|(\d{1,3}[.)]))\s+(.+)", ln) for ln in lines]
        if sum(m is not None for m in items) >= max(2, 0.6 * len(lines)) and items[0]:
            group += 1
            for line, match in zip(lines, items, strict=True):
                if match:
                    blocks.append(Block("li", clean(match[3]), level=1, number=match[2] or "", group=group))
                else:
                    blocks[-1].text += " " + clean(line)
            continue
        text = clean("\n".join(lines))
        short = len(lines) == 1 and len(text.split()) <= 9 and not re.search(r"[.!?:;,।]$", text)
        if short and (text.isupper() or re.match(r"\d+(\.\d+)*\.? \w", text) or text.istitle()):
            blocks.append(Block("h", text, level=2))
        else:
            blocks.append(Block("p", _unwrap(lines)))
    if not blocks:
        raise CannotRead("This file contains no text.")
    first = blocks[0].text if blocks[0].kind == "h" else ""
    return Document(first or title or path.stem, [Page(blocks)])


def _unwrap(lines: list[str]) -> str:
    """Lines that were broken at 80 characters belong together, short lines (an address) do not."""
    longest = max(len(ln) for ln in lines)
    out = lines[0].strip()
    for before, line in zip(lines, lines[1:], strict=False):
        out += (" " if longest > 50 and len(before) > 0.7 * longest else "\n") + line.strip()
    return clean(out)


def read_sheet(path: Path, *, title: str = "") -> Document:
    notes: list[str] = []
    if path.suffix.lower() in (".csv", ".tsv"):
        text = decode(path.read_bytes())
        try:
            dialect: Any = csv.Sniffer().sniff(text[:8000], delimiters=",;\t|")
        except csv.Error:
            dialect = csv.excel
        tables = [("", [[clean(c) for c in row] for row in csv.reader(io.StringIO(text), dialect)])]
    else:
        tables = _workbook(path)
    pages = []
    for group, (name, grid) in enumerate(tables, start=1):
        grid = [row for row in grid if any(row)]
        if len(grid) > MAX_ROWS + 1:
            notes.append(f"Only the first {MAX_ROWS} rows{f' of {name}' if name else ''} were read.")
            grid = grid[: MAX_ROWS + 1]
        while len(grid) > 2 and sum(1 for c in grid[0] if c) == 1 and len(grid[1]) > 1:  # a title above the table
            name = name or next(c for c in grid[0] if c)
            grid = grid[1:]
        looks = (
            len(grid) > 1 and all(grid[0][: len(grid[1])]) and not any(re.fullmatch(r"[\d.,₹$€%]+", c) for c in grid[0])
        )
        blocks = table_blocks(grid, group, header=looks)
        if blocks:
            pages.append(Page(blocks, title=name))
    if not pages:
        raise CannotRead("This table is empty.")
    readable = re.sub(r"[_-]+", " ", title or path.stem).strip()
    return Document(readable[:1].upper() + readable[1:], pages, notes)


def _workbook(path: Path) -> list[tuple[str, list[list[str]]]]:
    import openpyxl

    _check_zip(path)
    try:
        book = openpyxl.load_workbook(path, read_only=True, data_only=True)
    except Exception as exc:
        raise CannotRead("This spreadsheet cannot be opened. It may be damaged or protected.") from exc
    out = []
    for sheet in book.worksheets:
        grid = []
        for row in sheet.iter_rows(max_row=MAX_ROWS + 2, max_col=60, values_only=True):
            grid.append([_cell(v) for v in row])
        width = max((i + 1 for row in grid for i, c in enumerate(row) if c), default=0)
        out.append((str(sheet.title), [row[:width] for row in grid]))
    book.close()
    return out


def _cell(value: Any) -> str:
    if value is None:
        return ""
    if hasattr(value, "strftime"):
        midnight = not hasattr(value, "hour") or (value.hour == 0 and value.minute == 0 and hasattr(value, "year"))
        if hasattr(value, "year"):
            day = f"{value.day} {value:%B %Y}"
            return day if midnight else f"{day}, {value:%H:%M}"
        return f"{value:%H:%M}"
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return clean(str(value))


# --- Word ----------------------------------------------------------------------------------------

_W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def _check_zip(path: Path) -> None:
    try:
        with zipfile.ZipFile(path) as archive:
            if sum(i.file_size for i in archive.infolist()) > MAX_UNPACKED:
                raise CannotRead("This file is too large when it is unpacked.")
    except zipfile.BadZipFile as exc:
        raise CannotRead("This file cannot be opened. It may be damaged, or an old .doc or .xls file.") from exc


def _xml(archive: zipfile.ZipFile, name: str) -> Any:
    try:
        data = archive.read(name)
    except KeyError:
        return None
    parser = etree.XMLParser(resolve_entities=False, no_network=True, huge_tree=False)
    return etree.fromstring(data, parser)


def read_word(path: Path, *, title: str = "") -> Document:
    _check_zip(path)
    with zipfile.ZipFile(path) as archive:
        body = _xml(archive, "word/document.xml")
        if body is None:
            raise CannotRead("This is not a Word file (.docx).")
        styles = _heading_styles(_xml(archive, "word/styles.xml"))
        formats = _list_formats(_xml(archive, "word/numbering.xml"))
        core = _xml(archive, "docProps/core.xml")
    blocks: list[Block] = []
    counters: dict[tuple[str, int], int] = {}
    group, last_list = 0, ""
    root = body.find(f"{_W}body")
    for node in root if root is not None else []:
        if node.tag == f"{_W}sdt":  # a content control or a table of contents
            content = node.find(f"{_W}sdtContent")
            children = list(content) if content is not None else []
            children = [] if node.find(f".//{_W}docPartGallery[@{_W}val='Table of Contents']") is not None else children
        else:
            children = [node]
        for child in children:
            if child.tag == f"{_W}tbl":
                group, last_list = group + 1, ""
                blocks += _word_table(child, group)
            elif child.tag == f"{_W}p":
                text = _word_text(child)
                if not text:
                    continue
                style = child.find(f"{_W}pPr/{_W}pStyle")
                name = style.get(f"{_W}val") if style is not None else ""
                level = _outline(child) or styles.get(name, 0)
                numbering = child.find(f"{_W}pPr/{_W}numPr")
                if level:
                    blocks.append(Block("h", text.replace("\n", " "), level=level))
                    last_list = ""
                elif numbering is not None or re.search(r"list", name or "", re.I):
                    list_id = _value(numbering, "numId") or name
                    depth = int(_value(numbering, "ilvl") or 0)
                    if list_id != last_list:
                        group, last_list = group + 1, list_id
                    ordered = formats.get((list_id, depth), "decimal" if "number" in (name or "").lower() else "bullet")
                    mark = ""
                    if ordered not in ("bullet", "none"):
                        counters[list_id, depth] = counters.get((list_id, depth), 0) + 1
                        mark = f"{counters[list_id, depth]}."
                    blocks.append(Block("li", text.replace("\n", " "), level=depth + 1, number=mark, group=group))
                else:
                    blocks.append(Block("p", text))
                    last_list = ""
    if not blocks:
        raise CannotRead("This document contains no text.")
    first = next((b.text for b in blocks if b.kind == "h"), "")
    named = clean("".join(core.itertext("{http://purl.org/dc/elements/1.1/}title"))) if core is not None else ""
    return Document(first or named or title or path.stem, [Page(blocks)])


def _value(node: Any, name: str) -> str:
    child = node.find(f"{_W}{name}") if node is not None else None
    return str(child.get(f"{_W}val") or "") if child is not None else ""


def _outline(paragraph: Any) -> int:
    value = _value(paragraph.find(f"{_W}pPr"), "outlineLvl")
    return int(value) + 1 if value.isdigit() and int(value) < 6 else 0


def _heading_styles(styles: Any) -> dict[str, int]:
    """Word translates the names of styles ("Überschrift 1"), but not their outline level."""
    out: dict[str, int] = {}
    for style in styles.iter(f"{_W}style") if styles is not None else []:
        name = (_value(style, "name") or "").lower()
        found = re.fullmatch(r"heading (\d)", name)
        level = _outline(style) or (int(found[1]) if found else 0) or (1 if name == "title" else 0)
        if level:
            out[style.get(f"{_W}styleId")] = min(level, 6)
    return out


def _list_formats(numbering: Any) -> dict[tuple[str, int], str]:
    if numbering is None:
        return {}
    abstract: dict[str, dict[int, str]] = {}
    for node in numbering.iter(f"{_W}abstractNum"):
        abstract[node.get(f"{_W}abstractNumId")] = {
            int(lvl.get(f"{_W}ilvl")): _value(lvl, "numFmt") for lvl in node.iter(f"{_W}lvl")
        }
    out = {}
    for node in numbering.iter(f"{_W}num"):
        for depth, kind in abstract.get(_value(node, "abstractNumId"), {}).items():
            out[node.get(f"{_W}numId"), depth] = kind
    return out


def _word_text(node: Any) -> str:
    out = []
    for part in node.iter(f"{_W}t", f"{_W}tab", f"{_W}br", f"{_W}cr", f"{_W}noBreakHyphen"):
        if any(a.tag == f"{_W}del" for a in part.iterancestors()):  # text that was deleted with "track changes"
            continue
        out.append(part.text or "" if part.tag == f"{_W}t" else " " if part.tag == f"{_W}tab"
                   else "-" if part.tag == f"{_W}noBreakHyphen" else "\n")  # fmt: skip
    return clean("".join(out))


def _word_table(table: Any, group: int) -> list[Block]:
    grid = []
    for row in table.iter(f"{_W}tr"):
        cells: list[str] = []
        for cell in row.findall(f"{_W}tc"):
            span = _value(cell.find(f"{_W}tcPr"), "gridSpan")
            text = " ".join(t for t in (_word_text(p) for p in cell.iter(f"{_W}p")) if t).replace("\n", " ")
            cells += [text] * (int(span) if span.isdigit() else 1)
        grid.append(cells)
    if len(grid) == 1 or max((len(r) for r in grid), default=0) == 1:  # a box, not a table
        return [Block("p", text) for row in grid for text in row if text]
    marked = table.find(f".//{_W}tblHeader") is not None
    first_row = table.find(f"{_W}tblPr/{_W}tblLook")
    styled = first_row is not None and first_row.get(f"{_W}firstRow") == "1"
    return table_blocks(grid, group, header=marked or styled or None)
