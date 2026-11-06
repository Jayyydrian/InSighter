"""Small process-wide sliding-window limiter for expensive face inference."""

from collections import deque
import threading
import time
from collections.abc import Callable


class SlidingWindowRateLimiter:
    def __init__(
        self,
        limit: int,
        window_seconds: float,
        *,
        clock: Callable[[], float] = time.monotonic,
    ):
        if limit < 1 or window_seconds <= 0:
            raise ValueError("Rate-limit settings must be positive.")
        self._limit = limit
        self._window_seconds = window_seconds
        self._clock = clock
        self._timestamps: deque[float] = deque()
        self._lock = threading.Lock()

    def allow(self) -> bool:
        now = self._clock()
        with self._lock:
            while (
                self._timestamps
                and now - self._timestamps[0] >= self._window_seconds
            ):
                self._timestamps.popleft()
            if len(self._timestamps) >= self._limit:
                return False
            self._timestamps.append(now)
            return True


class KeyedSlidingWindowRateLimiter:
    def __init__(
        self,
        limit: int,
        window_seconds: float,
        *,
        max_keys: int = 4096,
        clock: Callable[[], float] = time.monotonic,
    ):
        if limit < 1 or window_seconds <= 0 or max_keys < 1:
            raise ValueError("Rate-limit settings must be positive.")
        self._limit = limit
        self._window_seconds = window_seconds
        self._max_keys = max_keys
        self._clock = clock
        self._timestamps: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def allow(self, key: str) -> bool:
        if not isinstance(key, str) or not key:
            raise ValueError("Rate-limit keys must be non-empty strings.")
        now = self._clock()
        with self._lock:
            expired_keys = []
            for existing_key, timestamps in self._timestamps.items():
                while (
                    timestamps
                    and now - timestamps[0] >= self._window_seconds
                ):
                    timestamps.popleft()
                if not timestamps:
                    expired_keys.append(existing_key)
            for expired_key in expired_keys:
                del self._timestamps[expired_key]

            timestamps = self._timestamps.get(key)
            if timestamps is None:
                if len(self._timestamps) >= self._max_keys:
                    return False
                timestamps = deque()
                self._timestamps[key] = timestamps
            if len(timestamps) >= self._limit:
                return False
            timestamps.append(now)
            return True
