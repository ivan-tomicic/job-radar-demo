from __future__ import annotations

import threading
import time


class TokenBucket:
    """Blocking token bucket: `rate_per_minute` tokens refill continuously, burst = capacity."""

    def __init__(self, rate_per_minute: float, capacity: float | None = None):
        self.rate = rate_per_minute / 60.0
        self.capacity = capacity if capacity is not None else max(1.0, rate_per_minute)
        self.tokens = self.capacity
        self.updated = time.monotonic()
        self._lock = threading.Lock()

    def _refill(self) -> None:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self.updated) * self.rate)
        self.updated = now

    def acquire(self, tokens: float = 1.0, max_wait: float = 300.0) -> None:
        deadline = time.monotonic() + max_wait
        while True:
            with self._lock:
                self._refill()
                if self.tokens >= tokens:
                    self.tokens -= tokens
                    return
                wait = (tokens - self.tokens) / self.rate if self.rate > 0 else max_wait
            if time.monotonic() + wait > deadline:
                raise TimeoutError("rate limiter wait exceeded")
            time.sleep(min(wait, 5.0))

    def drain(self) -> None:
        """Called after a provider 429: assume the window is exhausted."""
        with self._lock:
            self.tokens = 0.0
            self.updated = time.monotonic()
