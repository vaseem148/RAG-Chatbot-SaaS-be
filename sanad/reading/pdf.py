"""Read a PDF the way a person looks at it: columns, headings, lists, tables, and where each word stands.

PDFium gives characters with their boxes in the order of the file. From them this module builds words,
then lines, then finds tables (by their rules or by aligned cells), splits columns, and joins lines to
paragraphs. Page headers and footers that repeat are left out.

Coordinates are 1/10000 of the page as it is shown (rotation and cropping applied), y grows downwards.
"""

import ctypes
import re
import statistics
import unicodedata
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pypdfium2 as pdfium
from pypdfium2 import raw

from sanad.engine.text import clean
from sanad.reading.document import Block, CannotRead, Document, Page

UNIT = 10_000
BULLETS = "•‣◦▪▫●○■□➢➤✓✔–—*·"
_NUMBER = re.compile(r"(?:\d{1,3}|[a-zA-Z]|[ivxIVX]{1,4})[.)]")
_PAGE_NUMBER = re.compile(r"(?:page|seite|பக்கம்)?\s*\d{1,4}(?:\s*(?:of|/|von|-)\s*\d{1,4})?", re.IGNORECASE)


@dataclass
class W:
    """A word, or a drawn bullet."""

    text: str
    x0: float
    y0: float
    x1: float
    y1: float
    size: float  # font size in the units of the page height
    bold: bool = False


@dataclass
class Line:
    words: list[W]
    page: int = 0
    marker: str = ""  # bullet or number in front of it

    @property
    def x0(self) -> float:
        return self.words[0].x0

    @property
    def x1(self) -> float:
        return max(w.x1 for w in self.words)

    @property
    def y0(self) -> float:
        return min(w.y0 for w in self.words)

    @property
    def y1(self) -> float:
        return max(w.y1 for w in self.words)

    @property
    def size(self) -> float:
        return statistics.median(w.size for w in self.words)

    @property
    def bold(self) -> bool:
        return all(w.bold for w in self.words)

    @property
    def text(self) -> str:
        return " ".join(w.text for w in self.words)


@dataclass
class Table:
    x0: float
    y0: float
    x1: float
    y1: float
    rows: list[list[list[Line]]] = field(default_factory=list)  # row -> cell -> lines
    has_header: bool = True


Item = Line | Table


def read_pdf(path: Path, images_to: Path | None = None, *, max_pages: int = 300, title: str = "") -> Document:
    try:
        pdf = pdfium.PdfDocument(path)
    except pdfium.PdfiumError as exc:
        if "password" in str(exc).lower():
            raise CannotRead("This PDF is protected with a password. Remove the password and add it again.") from exc
        raise CannotRead("This file is not a PDF that can be opened. It may be damaged.") from exc
    notes = []
    if len(pdf) > max_pages:
        notes.append(f"Only the first {max_pages} of {len(pdf)} pages were read.")
    pages: list[tuple[list[Line], list[tuple[float, float, float, float]], tuple[float, float], str | None]] = []
    for index in range(min(len(pdf), max_pages)):
        page = pdf[index]
        width, height = page.get_size()
        words, rules, dots = _page_content(page, width, height)
        lines = [Line(w) for w in _segments(words)]
        _attach_dots(lines, dots)
        image = None
        if images_to is not None:
            image = f"page-{index + 1}.webp"
            _picture(page, width, images_to / image)
        pages.append((lines, rules, (width, height), image))
        page.close()
    if not any(lines for lines, *_ in pages):
        raise CannotRead("This PDF contains only pictures of text, for example a scan. Sanad cannot read pictures yet.")
    _drop_headers_and_footers([p[0] for p in pages])
    body = _body_size([p[0] for p in pages])
    sizes: list[float] = []
    for size in sorted(_heading_sizes([p[0] for p in pages], body), reverse=True):
        if not sizes or size < 0.96 * sizes[-1]:  # the same size differs a little from page to page
            sizes.append(size)
    counter = iter(range(1, 100_000))
    result = []
    for lines, rules, (width, height), image in pages:
        items = _take_tables(lines, rules)
        blocks: list[Block] = []
        for column in _columns(items):
            blocks += _blocks(column, body, sizes, lambda: next(counter))
        result.append(Page(blocks, width=width, height=height, image=image))
    meta = clean(pdf.get_metadata_dict().get("Title", "") or "")
    first = next((b.text for p in result[:2] for b in p.blocks if b.kind == "h" and b.level == 1), "")
    good_meta = meta and not re.search(r"\.(docx?|pdf|indd|html?|pptx?)$|^untitled|^microsoft word", meta, re.I)
    pdf.close()
    return Document((meta if good_meta else first) or title or path.stem, result, notes)


# --- Characters to words -------------------------------------------------------------------------


def _page_content(page: Any, width: float, height: float) -> tuple[list[W], list[Any], list[Any]]:
    to_x, to_y = ctypes.c_int(), ctypes.c_int()

    def place(left: float, bottom: float, right: float, top: float) -> tuple[float, float, float, float]:
        raw.FPDF_PageToDevice(page, 0, 0, UNIT, UNIT, 0, left, top, to_x, to_y)
        ax, ay = to_x.value, to_y.value
        raw.FPDF_PageToDevice(page, 0, 0, UNIT, UNIT, 0, right, bottom, to_x, to_y)
        bx, by = to_x.value, to_y.value
        return min(ax, bx), min(ay, by), max(ax, bx), max(ay, by)

    textpage = page.get_textpage()
    words: list[W] = []
    chars: list[tuple[str, tuple[float, float, float, float]]] = []
    size, bold, high = 0.0, False, 0

    def finish() -> None:
        if chars:
            text = unicodedata.normalize("NFC", "".join(_letter(c) for c, _ in chars))
            boxes = [b for _, b in chars]
            box = place(min(b[0] for b in boxes), min(b[1] for b in boxes),
                        max(b[2] for b in boxes), max(b[3] for b in boxes))  # fmt: skip
            if text.strip() and -200 < box[0] < UNIT and -200 < box[1] < UNIT:
                words.append(W(text, *box, size=size / height * UNIT, bold=bold))
            chars.clear()

    for i in range(textpage.count_chars()):
        code = raw.FPDFText_GetUnicode(textpage, i)
        if 0xD800 <= code < 0xDC00:  # first half of a character outside the basic plane
            high = code
            continue
        if 0xDC00 <= code < 0xE000 and high:
            code = 0x10000 + ((high - 0xD800) << 10) + (code - 0xDC00)
        high = 0
        char = chr(code) if code else ""
        if not char or char.isspace() or raw.FPDFText_IsGenerated(textpage, i) == 1:
            finish()
            continue
        if abs(raw.FPDFText_GetCharAngle(textpage, i)) > 0.1:  # turned text: watermarks, chart axes
            continue
        box = textpage.get_charbox(i, loose=True)
        new_size = _char_size(textpage, i)
        if chars:
            _, last = chars[-1]
            gap = box[0] - last[2]
            if gap > 0.28 * new_size or gap < -1.5 * new_size or abs(box[1] - last[1]) > 0.6 * new_size:
                finish()
        if not chars:
            size, bold = new_size, raw.FPDFText_GetFontWeight(textpage, i) >= 600
        chars.append(("-" if code == 2 else char, box))
    finish()
    textpage.close()

    rules, dots = [], []
    for shape in page.get_objects(filter=[raw.FPDF_PAGEOBJ_PATH], max_depth=3):
        left, bottom, right, top = shape.get_bounds()
        w, h = right - left, top - bottom
        if w >= 12 and h <= 2.5:
            rules.append(place(left, bottom, right, top))
        elif w >= 12 and 9 <= h <= 60:  # a filled header cell: its lower edge works as a rule
            rules.append(place(left, bottom, right, bottom + 0.5))
        elif 1.5 <= w <= 7 and 1.5 <= h <= 7 and 0.7 < w / h < 1.4:
            dots.append(place(left, bottom, right, top))
    return words, rules, dots


def _char_size(textpage: Any, index: int) -> float:
    size = float(raw.FPDFText_GetFontSize(textpage, index))
    matrix = raw.FS_MATRIX()
    if raw.FPDFText_GetMatrix(textpage, index, matrix):
        size *= (matrix.b**2 + matrix.d**2) ** 0.5 or 1.0
    return max(size, 1.0)


def _letter(char: str) -> str:
    """Ligatures become letters. Everything else stays as it is printed."""
    return unicodedata.normalize("NFKC", char) if "\ufb00" <= char <= "\ufb06" else char


# --- Words to lines ------------------------------------------------------------------------------


def _segments(words: list[W]) -> list[list[W]]:
    """Runs of words on one line without a wide gap: a line of a column, or a cell of a table."""
    rows: list[list[W]] = []
    for word in sorted(words, key=lambda w: (w.y0 + w.y1) / 2):
        middle = (word.y0 + word.y1) / 2
        for row in reversed(rows[-6:]):
            top, bottom = min(w.y0 for w in row[-4:]), max(w.y1 for w in row[-4:])
            height = min(bottom - top, word.y1 - word.y0)
            if top < middle < bottom and min(bottom, word.y1) - max(top, word.y0) > 0.55 * height:
                row.append(word)
                break
        else:
            rows.append([word])
    out: list[list[W]] = []
    for row in rows:
        row.sort(key=lambda w: w.x0)
        current = [row[0]]
        for word in row[1:]:
            # Page widths and heights have different units; a font size is measured in heights.
            gap = (word.x0 - current[-1].x1) * 0.707
            if gap > 1.15 * max(word.size, current[-1].size):
                out.append(current)
                current = [word]
            else:
                current.append(word)
        out.append(current)
    return out


def _attach_dots(lines: list[Line], dots: list[tuple[float, float, float, float]]) -> None:
    """Browsers draw the bullets of a list as small circles, not as text."""
    for _, y0, x1, y1 in dots:
        middle = (y0 + y1) / 2
        near = [ln for ln in lines if ln.y0 < middle < ln.y1 and 0 < ln.x0 - x1 < 260]
        if near:
            min(near, key=lambda ln: ln.x0 - x1).marker = "•"


def _drop_headers_and_footers(pages: list[list[Line]]) -> None:
    edge = Counter(
        (round(ln.y0 / 60), re.sub(r"\d+", "#", ln.text.lower()))
        for lines in pages
        for ln in {id(x): x for x in lines if x.y1 < 800 or x.y0 > 9150}.values()
    )
    bands = {place for (place, _), count in edge.items() if count > 1}
    for lines in pages:
        lines[:] = [
            ln for ln in lines
            if not ((ln.y1 < 800 or ln.y0 > 9150)
                    and (round(ln.y0 / 60) in bands or _PAGE_NUMBER.fullmatch(ln.text.strip())))
        ]  # fmt: skip


def _body_size(pages: list[list[Line]]) -> float:
    sizes: Counter[float] = Counter()
    for lines in pages:
        for line in lines:
            sizes[round(line.size)] += len(line.text)
    return float(sizes.most_common(1)[0][0]) if sizes else 120.0


def _heading_sizes(pages: list[list[Line]], body: float) -> list[float]:
    return [ln.size for lines in pages for ln in lines if ln.size > 1.1 * body and len(ln.text) < 160]


# --- Tables --------------------------------------------------------------------------------------


def _take_tables(lines: list[Line], rules: Sequence[tuple[float, float, float, float]]) -> list[Item]:
    tables = _ruled_tables(lines, rules)
    rest = [ln for ln in lines if not any(_inside(ln, t) for t in tables)]
    return [*tables, *_aligned_tables(rest)]


def _inside(line: Line, box: Table) -> bool:
    x, y = (line.x0 + line.x1) / 2, (line.y0 + line.y1) / 2
    return box.x0 - 20 <= x <= box.x1 + 20 and box.y0 - 10 <= y <= box.y1 + 10


def _ruled_tables(lines: list[Line], rules: Sequence[tuple[float, float, float, float]]) -> list[Table]:
    """Horizontal rules of the same width above each other enclose the rows of a table."""
    merged: list[list[float]] = []  # x0, x1, y
    for x0, y0, x1, y1 in sorted(rules, key=lambda r: (round(r[1] / 12), r[0])):
        y = (y0 + y1) / 2
        for rule in merged[-12:]:
            if abs(rule[2] - y) < 14 and x0 <= rule[1] + 40:
                rule[1] = max(rule[1], x1)
                break
        else:
            merged.append([x0, x1, y])
    stacks: list[list[list[float]]] = []
    for rule in sorted((r for r in merged if r[1] - r[0] > 1500), key=lambda r: r[2]):
        for stack in stacks:
            last = stack[-1]
            if abs(last[0] - rule[0]) < 60 and abs(last[1] - rule[1]) < 60 and rule[2] - last[2] < 2200:
                stack.append(rule)
                break
        else:
            stacks.append([rule])
    out = []
    for stack in stacks:
        if len(stack) < 2:
            continue
        x0, x1 = min(r[0] for r in stack), max(r[1] for r in stack)
        edges = [r[2] for r in stack]
        # The header may stand above the first rule.
        above = [ln for ln in lines if x0 - 20 <= ln.x0 and ln.x1 <= x1 + 20 and edges[0] - 420 < ln.y0 < edges[0]]
        near = _touching(above, edges[0])
        if near:
            edges.insert(0, min(ln.y0 for ln in near) - 5)
        inside = [
            ln
            for ln in lines
            if x0 - 20 <= ln.x0 and ln.x1 <= x1 + 20 and edges[0] <= ln.y0 and ln.y1 <= edges[-1] + 12
        ]
        table = _grid(inside, edges, x0, x1)
        if table is not None:
            out.append(table)
    return out


def _touching(above: list[Line], edge: float) -> list[Line]:
    """The lines directly above a rule: the header row, but not the paragraph before the table."""
    out: list[Line] = []
    limit = edge
    for line in sorted(above, key=lambda ln: -ln.y1):
        if line.y1 < limit - (0.6 if out else 1.6) * line.size:
            break
        out.append(line)
        limit = min(limit, line.y0)
    # One line of text in each row is a paragraph, not a header.
    rows = {round(ln.y0 / 40) for ln in out}
    return out if len(out) > len(rows) else []


def _grid(lines: list[Line], edges: list[float], x0: float, x1: float) -> Table | None:
    cuts = _free_columns(lines, x0, x1)
    if not cuts:
        return None
    borders = [x0, *cuts, x1]
    rows = []
    for top, bottom in zip(edges, edges[1:], strict=False):
        row: list[list[Line]] = [[] for _ in borders[1:]]
        for line in lines:
            if top - 12 <= (line.y0 + line.y1) / 2 < bottom + 2:
                middle = (line.x0 + line.x1) / 2
                column = next((c for c, right in enumerate(borders[1:]) if middle < right), len(row) - 1)
                row[column].append(line)
        if any(row):
            rows.append(row)
    if len(rows) < 2:
        return None
    return Table(x0, edges[0], x1, edges[-1], rows, has_header=all(rows[0]))


def _free_columns(lines: list[Line], x0: float, x1: float) -> list[float]:
    """The middles of the vertical strips that no line crosses."""
    spans = sorted((ln.x0, ln.x1) for ln in lines)
    cuts, reach = [], None
    for left, right in spans:
        if reach is not None and left - reach > 60:
            cuts.append((left + reach) / 2)
        reach = right if reach is None else max(reach, right)
    return [c for c in cuts if x0 < c < x1]


def _aligned_tables(lines: list[Line]) -> list[Item]:
    """Tables without rules: three or more rows whose cells begin at the same places."""
    rows: list[list[Line]] = []
    for line in sorted(lines, key=lambda ln: (ln.y0 + ln.y1) / 2):
        middle = (line.y0 + line.y1) / 2
        if rows and min(ln.y0 for ln in rows[-1]) < middle < max(ln.y1 for ln in rows[-1]):
            rows[-1].append(line)
        else:
            rows.append([line])
    out: list[Item] = []
    i = 0
    while i < len(rows):
        j = i
        starts = sorted(ln.x0 for ln in rows[i])
        while j + 1 < len(rows) and len(starts) >= 3:
            other = sorted(ln.x0 for ln in rows[j + 1])
            close = rows[j + 1][0].y0 - rows[j][0].y1 < 2.2 * rows[j][0].size
            if (
                len(other) != len(starts)
                or not close
                or any(abs(a - b) > 90 for a, b in zip(starts, other, strict=True))
            ):
                break
            j += 1
        if j - i >= 2:
            table_rows = [[[ln] for ln in sorted(row, key=lambda ln: ln.x0)] for row in rows[i : j + 1]]
            members = [ln for row in rows[i : j + 1] for ln in row]
            out.append(Table(min(m.x0 for m in members), members[0].y0, max(m.x1 for m in members),
                             members[-1].y1, table_rows, has_header=_looks_like_header(table_rows)))  # fmt: skip
        else:
            out += [ln for row in rows[i : j + 1] for ln in row]
        i = j + 1
    return out


def _looks_like_header(rows: list[list[list[Line]]]) -> bool:
    first, second = rows[0], rows[1]
    if all(c and c[0].bold for c in first) and not all(c and c[0].bold for c in second):
        return True

    def digits(row: list[list[Line]]) -> int:
        return sum(1 for c in row if c and re.search(r"\d", c[0].text))

    return digits(first) == 0 and digits(second) > 0


# --- Columns and reading order -------------------------------------------------------------------


def _columns(items: list[Item]) -> list[list[Item]]:
    """Split the page at the empty strip between columns, wherever it has one."""
    if not items:
        return []
    items = sorted(items, key=lambda i: (i.y0, i.x0))
    gap = _gutter(items)
    if gap is not None:
        left = [i for i in items if i.x1 <= gap + 1]
        return [*_columns(left), *_columns([i for i in items if i.x1 > gap + 1])]
    # A headline over the columns hides the strip: look for the longest part of the page that has one.
    best: tuple[int, int] | None = None
    for start in range(len(items)):
        if best is not None and len(items) - start <= best[1] - best[0]:
            break
        free = [(0.0, float(UNIT))]
        for end in range(start, len(items)):
            free = _subtract(free, items[end].x0, items[end].x1)
            if not any(a > 0 and b < UNIT for a, b in free) and end - start > 1:
                break
            longer = best is None or end - start > best[1] - best[0]
            if longer and end - start >= 5 and _gutter(items[start : end + 1]) is not None:
                best = (start, end)
    if best is None:
        return [items]
    start, end = best
    # The last, short line of a paragraph above the columns belongs to that paragraph.
    while start and end - start >= 5:
        above, first = items[start - 1], items[start]
        beside = any(i is not first and i.y0 < (first.y0 + first.y1) / 2 < i.y1 for i in items)
        if beside or first.y0 - above.y1 > 0.5 * (first.y1 - first.y0) or abs(first.x0 - above.x0) > 60:
            break
        start += 1
    return [*([items[:start]] if start else []), *_columns(items[start : end + 1]), *_columns(items[end + 1 :])]


def _subtract(free: list[tuple[float, float]], x0: float, x1: float) -> list[tuple[float, float]]:
    out = []
    for a, b in free:
        if x1 <= a or x0 >= b:
            out.append((a, b))
            continue
        if x0 - a > 110:
            out.append((a, x0))
        if b - x1 > 110:
            out.append((x1, b))
    return out


def _gutter(items: list[Item]) -> float | None:
    left, right = min(i.x0 for i in items), max(i.x1 for i in items)
    if right - left < 3500:
        return None
    free = [(left, right)]
    for item in items:
        free = _subtract(free, item.x0, item.x1)
    for a, b in sorted(free, key=lambda f: f[0] - f[1]):
        if a - left < 1800 or right - b < 1800:
            continue
        sides = ([i for i in items if i.x1 <= a + 1], [i for i in items if i.x0 >= b - 1])
        if all(len(s) >= 2 for s in sides) and all(max(i.x1 for i in s) - min(i.x0 for i in s) > 1800 for s in sides):
            return (a + b) / 2
    return None


# --- Lines to blocks -----------------------------------------------------------------------------


def _blocks(items: list[Item], body: float, sizes: list[float], new_group: Callable[[], int]) -> list[Block]:
    lines = [i for i in items if isinstance(i, Line)]
    right = max((ln.x1 for ln in lines), default=0.0)
    left = min((ln.x0 for ln in lines), default=0.0)
    leading = _leading(lines)
    out: list[Block] = []
    current: list[Line] = []
    group, indent = 0, 0.0

    def finish() -> None:
        nonlocal group, indent
        if not current:
            return
        first = current[0]
        text, words = _join(current)
        sentence = text.endswith((".", ":", ";", ",")) and len(text.split()) > 8
        heading = first.size > (1.6 if sentence else 1.1) * body and len(text) < 160
        if heading and first.marker != "•":
            marker = ""  # "1. Your order" is a headline with a number, not an item of a list
        else:
            marker, text, words = _marker(first, text, words)
        size = first.size
        if not heading and first.bold and all(ln.bold for ln in current) and size > 0.95 * body:
            heading = len(text.split()) <= 12 and not text.endswith((".", ":", ";", ",")) and not marker
        if heading and not marker:
            level = next((n for n, s in enumerate(sizes, start=1) if size >= 0.96 * s), len(sizes) + 1)
            out.append(Block("h", text, level=min(level, 6), words=words))
            group = 0
        elif marker:
            if not group or not out or out[-1].kind != "li":
                group, indent = new_group(), first.x0
            level = 1 + int(first.x0 - indent > 150)
            out.append(Block("li", text, level=level, number=marker if marker != "•" else "", group=group, words=words))
        else:
            out.append(Block("p", text, words=words))
            group = 0
        current.clear()

    for item in items:
        if isinstance(item, Table):
            finish()
            out += _table_blocks(item, new_group())
            continue
        if current and _new_block(current, item, leading, left, right):
            finish()
        current.append(item)
    finish()
    return [b for b in out if b.text]


def _leading(lines: list[Line]) -> dict[int, float]:
    """The usual distance between two lines, for each font size."""
    steps: dict[int, list[float]] = {}
    for a, b in zip(lines, lines[1:], strict=False):
        if abs(a.size - b.size) < 4 and 0.8 * b.size < b.y1 - a.y1 < 2.4 * b.size:
            steps.setdefault(round(b.size / 4), []).append(b.y1 - a.y1)
    return {size: min(_common(found), 1.75 * size * 4) for size, found in steps.items()}


def _common(values: list[float]) -> float:
    """The most frequent value, and of equally frequent ones the smallest."""
    counts = Counter(round(v / 6) for v in values)
    best = max(counts.values())
    return min(k for k, c in counts.items() if c == best) * 6.0


def _new_block(current: list[Line], line: Line, leading: dict[int, float], left: float, right: float) -> bool:
    last = current[-1]
    if line.marker or _starts_with_marker(line) or abs(line.size - last.size) > 0.08 * last.size:
        return True
    if line.bold != last.bold and (line.bold or all(ln.bold for ln in current)):
        return True
    step = line.y1 - last.y1
    usual = leading.get(round(line.size / 4), 1.5 * line.size)
    if step > 1.17 * usual or step < 0:
        return True
    ended = last.text.rstrip().endswith((".", "!", "?", ":", "।"))
    short = last.x1 < right - 0.22 * (right - left)
    indented = line.x0 - current[0].x0 > 0.7 * line.size and len(current) > 1 and not current[0].marker
    return ended and (short or indented) and line.text[:1].isupper() and not _starts_with_marker(current[0])


def _starts_with_marker(line: Line) -> bool:
    if line.marker:
        return True
    first = line.words[0].text
    if first[0] in BULLETS and (len(first) == 1 and len(line.words) > 1):
        return True
    return len(line.words) > 1 and _NUMBER.fullmatch(first) is not None and line.size < 400 and not _is_initial(line)


def _is_initial(line: Line) -> bool:
    """ "A. Kumar" and "I. Introduction" look alike; a letter counts only when a list is likely."""
    return (
        re.fullmatch(r"[A-Z]\.", line.words[0].text) is not None
        and line.words[1].text[:1].isupper()
        and len(line.words) < 4
    )


def _marker(first: Line, text: str, words: list[Any]) -> tuple[str, str, list[Any]]:
    if first.marker:
        return first.marker, text, words
    if not _starts_with_marker(first):
        return "", text, words
    marker, _, rest = text.partition(" ")
    cut = len(marker) + 1
    moved = [(a - cut, b - cut, *box) for a, b, *box in words if a >= cut]
    return ("•" if marker in BULLETS else marker), rest, moved


def _join(lines: list[Line]) -> tuple[str, list[Any]]:
    """The text of the lines, and for each word its place in the text and on the page."""
    text = ""
    words: list[tuple[int, ...]] = []
    for line in lines:
        for word in line.words:
            if text:
                broken = text[-1] in "-\u00ad" and len(text) > 1 and text[-2].isalpha() and word is line.words[0]
                if broken and word.text[:1].islower():
                    text = text[:-1]
                elif not (broken or (text[-1] == "\u00ad")):
                    text += " "
            start = len(text)
            text += word.text
            words.append((start, len(text), round(word.x0), round(word.y0), round(word.x1), round(word.y1)))
    return text, words


def _table_blocks(table: Table, group: int) -> list[Block]:
    rows = [[_join(sorted(cell, key=lambda ln: (ln.y0, ln.x0))) for cell in row] for row in table.rows]
    header = [text for text, _ in rows[0]] if table.has_header else [""] * len(rows[0])
    out = []
    for row in rows[1:] if table.has_header else rows:
        text, words, cells = "", [], []
        for name, (value, places) in zip(header, row, strict=True):
            if not value:
                continue
            text += ("; " if text else "") + (f"{name}: " if name else "")
            words += [(a + len(text), b + len(text), *box) for a, b, *box in places]
            text += value
            cells.append((name, value))
        if cells:
            out.append(Block("tr", text, group=group, cells=cells, words=words))
    return out


def _picture(page: Any, width: float, path: Path) -> None:
    """Sharp enough to read on a good screen, small enough to load at once."""
    scale = min(2.0, 1240 / width)
    bitmap = page.render(scale=scale, rev_byteorder=True)
    bitmap.to_pil().convert("RGB").save(path, "WEBP", quality=78, method=4)
