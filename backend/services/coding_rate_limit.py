"""Per-user bounded sliding-window rate limiter for coding execution endpoints.

Bounded in-memory OrderedDict storage (LRU cap + expired timestamp pruning)
avoids unbounded memory growth with zero new dependencies or schema changes.
Designed for Render's single-worker Uvicorn deployment; horizontal scaling to
multiple workers would require a shared Redis store or database table.
"""

from __future__ import annotations

import os
import threading
import time
from collections import OrderedDict, deque

MAX_TRACKED_KEYS = 10_000
DEFAULT_WINDOW_SECONDS = 60
DEFAULT_RUN_LIMIT = 15
DEFAULT_SUBMIT_LIMIT = 10


class CodingRateLimitExceeded(Exception):
    """Raised when a user exceeds the coding execution rate limit."""

    def __init__(self, retry_after: int):
        super().__init__("Too many coding execution requests. Please wait before trying again.")
        self.retry_after = max(1, int(retry_after))


class BoundedUserRateLimiter:
    def __init__(self, max_keys: int = MAX_TRACKED_KEYS):
        self._max_keys = max_keys
        self._lock = threading.Lock()
        self._buckets: OrderedDict[tuple[int, str], deque[float]] = OrderedDict()

    def check_and_record(self, user_id: int, action: str, limit: int, window_seconds: int) -> None:
        now = time.monotonic()
        cutoff = now - window_seconds
        key = (int(user_id), action)
        with self._lock:
            dq = self._buckets.get(key)
            if dq is None:
                dq = deque()
                self._buckets[key] = dq
            else:
                self._buckets.move_to_end(key)

            while dq and dq[0] <= cutoff:
                dq.popleft()

            if len(dq) >= limit:
                retry_after = int(max(1, round(dq[0] + window_seconds - now)))
                raise CodingRateLimitExceeded(retry_after)

            dq.append(now)

            while len(self._buckets) > self._max_keys:
                self._buckets.popitem(last=False)

    def reset(self) -> None:
        with self._lock:
            self._buckets.clear()


_limiter = BoundedUserRateLimiter()


def _int_env(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    if not raw:
        return default
    try:
        value = int(raw)
        return value if value > 0 else default
    except ValueError:
        return default


def enforce_coding_rate_limit(user_id: int, action: str) -> None:
    window = _int_env("CODING_RATE_WINDOW_SECONDS", DEFAULT_WINDOW_SECONDS)
    if action == "run":
        limit = _int_env("CODING_RUN_RATE_LIMIT", DEFAULT_RUN_LIMIT)
    elif action == "submit":
        limit = _int_env("CODING_SUBMIT_RATE_LIMIT", DEFAULT_SUBMIT_LIMIT)
    else:
        raise ValueError(f"Unknown coding rate limit action: {action}")
    _limiter.check_and_record(user_id, action, limit, window)


def reset_coding_rate_limits() -> None:
    _limiter.reset()
