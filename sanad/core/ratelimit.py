"""Token buckets in memory, one set per instance.

They stop guessing of passwords and runaway scripts cheaply. Nothing is wrong when they forget: plan
limits are counted in the database. With several instances the real limit is that much higher.
"""

import math
import time
from dataclasses import dataclass

from fastapi import Request

from sanad.core.errors import AppError

MAX_BUCKETS = 50_000


@dataclass
class _Bucket:
    tokens: float
    updated: float


class RateLimiter:
    def __init__(self, *, enabled: bool = True) -> None:
        self.enabled = enabled
        self._buckets: dict[str, _Bucket] = {}

    def hit(self, key: str, *, capacity: int, per_seconds: float) -> None:
        """Take one token or answer 429 with Retry-After."""
        if not self.enabled:
            return
        now = time.monotonic()
        rate = capacity / per_seconds
        bucket = self._buckets.get(key)
        if bucket is None:
            if len(self._buckets) >= MAX_BUCKETS:
                self._buckets.clear()
            bucket = self._buckets[key] = _Bucket(tokens=capacity, updated=now)
        bucket.tokens = min(capacity, bucket.tokens + (now - bucket.updated) * rate)
        bucket.updated = now
        if bucket.tokens < 1:
            wait = math.ceil((1 - bucket.tokens) / rate)
            raise AppError("RATE_LIMITED", "That was a lot at once. Please wait a moment.", 429, {"retryAfter": wait})
        bucket.tokens -= 1


def client_ip(request: Request) -> str:
    # uvicorn's --proxy-headers has already put the visitor's address into request.client.
    return request.client.host if request.client else "unknown"
