"""Per-key token-bucket rate limiter for the intake path (arch §5).

The intake path accepts requests keyed on a not-yet-reserved identity, so it must be tightly
slot-limited to blunt abuse/DoS. Each key gets a bucket of `capacity` tokens refilling at
`refill_per_sec`; `allow(key)` consumes one if available. Clock is injected for deterministic tests.
"""
from __future__ import annotations

import time
from typing import Callable


class RateLimiter:
    def __init__(self, capacity: int, refill_per_sec: float,
                 clock: Callable[[], float] = time.monotonic) -> None:
        if capacity <= 0:
            raise ValueError("capacity must be > 0")
        if refill_per_sec < 0:
            raise ValueError("refill_per_sec must be >= 0")
        self._capacity = float(capacity)
        self._refill = float(refill_per_sec)
        self._clock = clock
        self._buckets: dict[str, tuple[float, float]] = {}  # key -> (tokens, last_ts)

    def allow(self, key: str) -> bool:
        """Consume a token for `key`. True if one was available (request allowed), else False."""
        now = self._clock()
        tokens, last = self._buckets.get(key, (self._capacity, now))
        tokens = min(self._capacity, tokens + (now - last) * self._refill)
        if tokens >= 1.0:
            self._buckets[key] = (tokens - 1.0, now)
            return True
        self._buckets[key] = (tokens, now)
        return False
