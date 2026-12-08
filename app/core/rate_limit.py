import math
import threading
import time
from collections import deque
from collections.abc import Callable

from fastapi import HTTPException, Request, status

from app.services.audit import get_client_ip


class SlidingWindowRateLimiter:
    def __init__(self, *, max_tracked_keys: int = 10_000) -> None:
        self._hits: dict[str, deque[float]] = {}
        self._lock = threading.Lock()
        self._max_tracked_keys = max_tracked_keys

    def check(self, key: str, *, max_requests: int, window_seconds: int) -> None:
        now = time.monotonic()
        cutoff = now - window_seconds

        with self._lock:
            if len(self._hits) >= self._max_tracked_keys and key not in self._hits:
                self._prune(now, window_seconds)

            bucket = self._hits.get(key)
            if bucket is None:
                bucket = deque()
                self._hits[key] = bucket

            while bucket and bucket[0] <= cutoff:
                bucket.popleft()

            if len(bucket) >= max_requests:
                retry_after = max(1, math.ceil(window_seconds - (now - bucket[0])))
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Too many requests. Please slow down and try again shortly.",
                    headers={"Retry-After": str(retry_after)},
                )

            bucket.append(now)

    def _prune(self, now: float, min_window: int) -> None:
        cutoff = now - max(min_window, 3600)
        stale_keys = [
            k for k, timestamps in self._hits.items()
            if not timestamps or timestamps[-1] <= cutoff
        ]
        for k in stale_keys:
            del self._hits[k]

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


rate_limiter = SlidingWindowRateLimiter()


def rate_limit(
    scope: str, *, max_requests: int, window_seconds: int = 60
) -> Callable[[Request], None]:
    def dependency(request: Request) -> None:
        client_ip = get_client_ip(request) or "unknown"
        rate_limiter.check(
            f"{scope}:{client_ip}",
            max_requests=max_requests,
            window_seconds=window_seconds,
        )

    return dependency
