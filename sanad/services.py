"""What the parts of the application share. One instance per app."""

import asyncio
from collections.abc import Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from sanad.core.config import Settings
from sanad.core.db import Database
from sanad.core.events import EventHub
from sanad.core.fetch import Fetcher
from sanad.core.jobs import JobRunner
from sanad.core.ratelimit import RateLimiter
from sanad.engine.models import Models

if TYPE_CHECKING:
    from sanad.engine.claude import Claude


@dataclass
class Services:
    settings: Settings
    db: Database
    models: Models
    claude: "Claude"
    hub: EventHub
    jobs: JobRunner
    fetcher: Fetcher
    limiter: RateLimiter
    tasks: set[asyncio.Task[None]] = field(default_factory=set)

    def background(self, work: Coroutine[Any, Any, None]) -> None:
        """Work that goes on when the browser that asked for it has left."""
        task = asyncio.create_task(work)
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def finish(self, seconds: float = 10) -> None:
        if self.tasks:
            _, late = await asyncio.wait(self.tasks, timeout=seconds)
            for task in late:
                task.cancel()
