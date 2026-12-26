"""PostgreSQL for development and tests without an installation.

`pgserver` brings real PostgreSQL 16 programs with pgvector as a Python wheel. It is a development
dependency and imported late: production always sets DATABASE_URL and never comes here.
"""

import json
import subprocess
import time
from pathlib import Path
from typing import Any

_servers: dict[Path, Any] = {}

RECOVERY_SECONDS = 120


def embedded_database_url(data_dir: str | Path) -> str:
    """Start (or join) the server for `data_dir` and return its postgresql:// address."""
    path = Path(data_dir).expanduser().resolve()
    server = _servers.get(path)
    if server is None:
        path.parent.mkdir(parents=True, exist_ok=True)
        server = _servers[path] = _start(path)
    return str(server.get_uri("postgres"))


def _start(path: Path) -> Any:
    try:
        from pgserver.postgres_server import PostgresServer, get_server
    except ImportError as exc:  # pragma: no cover - only without the development dependencies
        raise RuntimeError(
            "DATABASE_URL is not set and pgserver is not installed. Run `uv sync` or set DATABASE_URL."
        ) from exc

    _forget_dead_users(path)
    try:
        # "stop": the server stops together with the last process that uses it.
        return get_server(path, cleanup_mode="stop")
    except subprocess.TimeoutExpired:
        # After a hard kill PostgreSQL first replays its log, which can take longer than the
        # 10 seconds pgserver allows. The server is still coming up, so wait for it.
        deadline = time.monotonic() + RECOVERY_SECONDS
        while not _is_ready(path):
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)
        PostgresServer._instances.pop(path, None)
        return get_server(path, cleanup_mode="stop")


def _is_ready(path: Path) -> bool:
    """The last line of postmaster.pid is the server's own status."""
    try:
        lines = (path / "postmaster.pid").read_text().split("\n")
    except OSError:
        return False
    return len(lines) > 7 and lines[7].strip() == "ready"


def _forget_dead_users(path: Path) -> None:
    """A killed process never leaves pgserver's list of users, and the server would then never stop."""
    import psutil

    handles = path / ".handle_pids.json"
    try:
        pids = json.loads(handles.read_text())
    except (FileNotFoundError, ValueError):  # a new server, or another process is writing the list right now
        return
    alive = [pid for pid in pids if psutil.pid_exists(pid)]
    if alive != pids:
        handles.write_text(json.dumps(alive))
