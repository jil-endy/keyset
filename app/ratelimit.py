"""Block repeated failed logins to stop password guessing.

Counts failures per email address and per IP address. After MAX_FAILURES
within WINDOW_SECONDS, further attempts are refused until the oldest failure
ages out. Kept in memory: fine for one server process. Use Redis or the
database if you run several servers.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

MAX_FAILURES = 5
WINDOW_SECONDS = 15 * 60


class LoginLimiter:
    def __init__(self, max_failures: int = MAX_FAILURES, window: int = WINDOW_SECONDS, clock=time.monotonic):
        self.max_failures = max_failures
        self.window = window
        self.clock = clock
        self._failures: dict[str, deque[float]] = defaultdict(deque)

    def _prune(self, key: str) -> deque[float]:
        q = self._failures[key]
        cutoff = self.clock() - self.window
        while q and q[0] < cutoff:
            q.popleft()
        return q

    def retry_after(self, *keys: str) -> int:
        """Seconds until a login may be tried again, or 0 if allowed now."""
        wait = 0
        for key in keys:
            q = self._prune(key)
            if len(q) >= self.max_failures:
                wait = max(wait, int(q[0] + self.window - self.clock()) + 1)
        return wait

    def record_failure(self, *keys: str) -> None:
        now = self.clock()
        for key in keys:
            self._failures[key].append(now)

    def reset(self, *keys: str) -> None:
        for key in keys:
            self._failures.pop(key, None)
