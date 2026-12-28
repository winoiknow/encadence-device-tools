"""Sliding-window rate limits, in memory."""

import time
from collections import deque

WINDOW_S = 60


class RateLimiter:
    def __init__(self, clock=time.monotonic):
        self._clock = clock
        self._hits: dict[object, deque[float]] = {}

    def allow(self, key, per_minute: int) -> bool:
        now = self._clock()
        if len(self._hits) > 10_000:  # e.g. pairing attempts from many addresses
            self._hits = {k: h for k, h in self._hits.items() if h and h[-1] > now - WINDOW_S}
        hits = self._hits.setdefault(key, deque())
        while hits and hits[0] <= now - WINDOW_S:
            hits.popleft()
        if len(hits) >= per_minute:
            return False
        hits.append(now)
        return True
