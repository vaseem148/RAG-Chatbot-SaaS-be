"""Build the documents and the website of the made-up company Kuruvi Fibre.

The results are part of the repository, so nobody has to run this to use Sanad. Run it after a change
in demo/src. It needs Chrome for the PDF files and python-docx for the Word files:

    uv run --with python-docx python scripts/build_demo_files.py
"""

import html
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "demo" / "src"
FILES = ROOT / "demo" / "files"
SITE = ROOT.parent / "sanad-web" / "public" / "kuruvi"
PDFS = ("plans-and-prices", "router-guide", "terms-of-service", "staff-handbook")
WORD = ("refunds-and-cancellation", "pudhiya-inaippu")
CHROME = os.environ.get("CHROME_PATH") or next(
    (
        p
        for p in (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            "/usr/bin/google-chrome",
            "/usr/bin/chromium",
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
        )
        if Path(p).exists()
    ),
    "chrome",
)


def make_pdf(name: str) -> str:
    out = FILES / f"{name}.pdf"
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as profile:
        subprocess.run(
            [
                CHROME,
                "--headless=new",
                "--disable-gpu",
                "--no-first-run",
                f"--user-data-dir={profile}",
                "--no-pdf-header-footer",
                "--virtual-time-budget=4000",
                f"--print-to-pdf={out}",
                (SRC / f"{name}.html").as_uri(),
            ],
            check=True,
            capture_output=True,
            timeout=90,
        )
    return f"{out.name}: {out.stat().st_size / 1024:.0f} KB"


def make_word(name: str) -> str:
    """The few Markdown shapes that the two papers use, written with Word's own styles."""
    import docx
    from docx.shared import Pt, RGBColor

    doc = docx.Document()
    normal = doc.styles["Normal"]
    normal.font.name = "Nirmala UI"
    normal.font.size = Pt(11)
    for level in (1, 2):
        style = doc.styles[f"Heading {level}"]
        style.font.name = "Nirmala UI"
        style.font.color.rgb = RGBColor(0x4A, 0x23, 0x14)
    lines = (SRC / f"{name}.md").read_text(encoding="utf-8").splitlines()
    i = 0
    while i < len(lines):
        line = lines[i]
        if line.startswith("## "):
            doc.add_heading(line[3:], 2)
        elif line.startswith("# "):
            doc.add_heading(line[2:], 1)
        elif line.startswith("- "):
            doc.add_paragraph(line[2:], style="List Bullet")
        elif line.startswith("|"):
            rows = []
            while i < len(lines) and lines[i].startswith("|"):
                cells = [c.strip() for c in lines[i].strip("|").split("|")]
                if not all(re.fullmatch(r"-+", c) for c in cells):
                    rows.append(cells)
                i += 1
            table = doc.add_table(rows=0, cols=len(rows[0]))
            table.style = "Light Grid Accent 1"
            for cells in rows:
                for cell, text in zip(table.add_row().cells, cells, strict=True):
                    cell.text = text
            continue
        elif line.strip():
            doc.add_paragraph(line)
        i += 1
    doc.core_properties.author = "Kuruvi Fibre"
    doc.core_properties.title = lines[0].lstrip("# ")
    out = FILES / f"{name}.docx"
    doc.save(str(out))
    return f"{out.name}: {out.stat().st_size / 1024:.0f} KB"


def make_site() -> str:
    pages = json.loads((SRC / "site" / "pages.json").read_text(encoding="utf-8"))
    layout = (SRC / "site" / "layout.html").read_text(encoding="utf-8")
    (SITE / "help").mkdir(parents=True, exist_ok=True)
    (SITE / "fonts").mkdir(exist_ok=True)
    (SITE / "files").mkdir(exist_ok=True)

    def link(page: dict[str, str]) -> str:
        return f"/kuruvi/{page['file']}"

    for page in pages:
        related = [p for p in pages if p["group"] == page["group"] and p is not page]
        related += [p for p in pages if p["group"] != page["group"]][: 4 - len(related)]
        body = (SRC / "site" / Path(page["file"]).name).read_text(encoding="utf-8")
        out = (
            layout.replace("{{title}}", html.escape(page["title"]))
            .replace("{{teaser}}", html.escape(page["teaser"]))
            .replace("{{group}}", page["group"])
            .replace("{{related}}", "".join(f'<li><a href="{link(p)}">{p["title"]}</a></li>' for p in related))
            .replace("{{body}}", body.rstrip())
        )
        (SITE / page["file"]).write_text(out, encoding="utf-8", newline="\n")
    groups = ""
    for group in ("Start", "Bills", "Repair", "Extras"):
        items = "".join(
            f'<li><a href="{link(p)}"><b>{p["title"]}</b><span>{html.escape(p["teaser"])}</span></a></li>'
            for p in pages
            if p["group"] == group
        )
        groups += f"<div><h3>{group}</h3><ul>{items}</ul></div>"
    index = (SRC / "site" / "index.html").read_text(encoding="utf-8").replace("{{groups}}", groups)
    (SITE / "index.html").write_text(index, encoding="utf-8", newline="\n")
    for name in ("site.css", "site.js", "bird.svg"):
        shutil.copyfile(SRC / "site" / name, SITE / name)
    for font in (SRC / "fonts").glob("*latin*.woff2"):
        shutil.copyfile(font, SITE / "fonts" / font.name)
    for name in ("plans-and-prices", "router-guide", "terms-of-service"):
        shutil.copyfile(FILES / f"{name}.pdf", SITE / "files" / f"{name}.pdf")
    return f"website: {len(pages) + 1} pages in {SITE}"


def main() -> None:
    FILES.mkdir(parents=True, exist_ok=True)
    only = set(sys.argv[1:])
    if not only or "pdf" in only:
        with ThreadPoolExecutor(4) as pool:
            for line in pool.map(make_pdf, PDFS):
                print(line)
    if not only or "word" in only:
        for name in WORD:
            print(make_word(name))
    if not only or "site" in only:
        print(make_site())


if __name__ == "__main__":
    main()
