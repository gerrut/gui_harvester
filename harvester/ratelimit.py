"""Rate limiter shared by all harvest threads.

Requests to one key (the host of the endpoint) are spread evenly: with the
default of 3 requests per 15 seconds there is one request every 5 seconds,
instead of a burst of 3 followed by a pause. A sliding window check on top
guarantees that never more than ``max_requests`` fall within ``window_seconds``.
Different sets harvested from the same server share one budget.
"""
from __future__ import annotations

import threading
import time
from collections import defaultdict, deque


class RateLimiter:
    def __init__(self, max_requests: int = 3, window_seconds: float = 15.0):
        self.max_requests = max(1, int(max_requests))
        self.window = float(window_seconds)
        self.interval = self.window / self.max_requests
        self._lock = threading.Lock()
        self._hits: dict[str, deque] = defaultdict(deque)
        self._next: dict[str, float] = {}

    def acquire(self, key: str, stop_event: threading.Event | None = None) -> bool:
        """Block until a request to ``key`` is allowed. Returns False when stopped."""
        while True:
            with self._lock:
                now = time.monotonic()
                hits = self._hits[key]
                while hits and now - hits[0] >= self.window:
                    hits.popleft()
                wait = self._next.get(key, 0.0) - now
                if len(hits) >= self.max_requests:
                    wait = max(wait, self.window - (now - hits[0]))
                if wait <= 0:
                    hits.append(now)
                    self._next[key] = now + self.interval
                    return True
                wait += 0.01
            if stop_event is not None:
                if stop_event.wait(wait):
                    return False
            else:
                time.sleep(wait)
