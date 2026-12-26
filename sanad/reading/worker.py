"""`python -m sanad.reading.worker <kind> <file> <folder>`: read one file in a process of its own.

Files come from strangers and PDF parsers are large C programs. A file that hangs or eats memory takes
down this process, never the server. The result is `document.json` in the folder, and the pictures of
the pages next to it.
"""

import json
import os
import sys
from collections.abc import Callable
from pathlib import Path

from sanad.reading.document import CannotRead, Document

MEMORY_LIMIT = 1_500_000_000


def _limit_memory() -> None:
    try:
        import resource
    except ImportError:  # Windows, development only: the time limit of the parent still holds
        return
    resource.setrlimit(resource.RLIMIT_AS, (MEMORY_LIMIT, MEMORY_LIMIT))  # type: ignore[attr-defined,unused-ignore]


def read(kind: str, path: Path, folder: Path, title: str, max_pages: int) -> Document:
    if kind == "pdf":
        from sanad.reading.pdf import read_pdf

        return read_pdf(path, folder, max_pages=max_pages, title=title)
    from sanad.reading import plain, web

    readers: dict[str, Callable[..., Document]] = {
        "docx": plain.read_word, "html": web.read_html, "md": web.read_markdown,
        "txt": plain.read_text, "sheet": plain.read_sheet,
    }  # fmt: skip
    return readers[kind](path, title=title)


def main() -> None:
    kind, file, folder, title, max_pages = sys.argv[1:6]
    _limit_memory()
    out = Path(folder)
    try:
        document = read(kind, Path(file), out, title, int(max_pages))
        result = {"ok": True, "document": document.to_json()}
    except CannotRead as exc:
        result = {"ok": False, "error": str(exc)}
    except MemoryError:
        result = {"ok": False, "error": "This file needs too much memory to be read."}
    (out / "document.json").write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    sys.stdout.flush()
    os._exit(0)  # no waiting for the clean-up of C libraries


if __name__ == "__main__":
    main()
