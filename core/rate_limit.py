"""Per-user request limits: an in-memory sliding window, used as a route dependency.

`Depends(rate_limit("extract"))` counts the signed-in user's calls to that
bucket and answers 429 `{"code": "too_many_requests", "retry_after": N}` (plus
a `Retry-After` header) once any of its windows is full. A refused call is not
counted, so a client that waits `retry_after` seconds always gets through.

In memory on purpose: Render runs one worker, and per-minute/hour windows may
reset on a deploy. With N workers each would keep its own window (N× looser),
so revisit this then. The daily Gemini cap is in Postgres instead (see
`services/extraction/ai_budget.py`), since it must survive restarts.
"""
import math
import time
from collections import deque
from typing import Callable, Deque, Dict, Hashable, List, Tuple

from fastapi import Depends, Request

from core.security import get_current_user
from services.auth.client_info import client_info

# bucket -> [(max calls, window seconds), ...]
LIMITS: Dict[str, List[Tuple[int, int]]] = {
    "extract": [(10, 60), (60, 3600)],
    "import_preview": [(5, 60), (30, 3600)],
    # /export and /export/count share one bucket.
    "export": [(6, 60)],
    # Per-IP limit on creating new in-memory demo sandboxes.
    "demo_start": [(10, 3600)],
}


class TooManyRequestsError(Exception):
    """The user hit a per-bucket limit (429 too_many_requests)."""

    def __init__(self, retry_after: float):
        super().__init__(f"Too many requests; retry in {retry_after:.0f}s")
        self.retry_after = max(1, math.ceil(retry_after))


class SlidingWindowLimiter:
    def __init__(self, limits: Dict[str, List[Tuple[int, int]]], clock: Callable[[], float] = time.monotonic):
        self.limits = limits
        self.clock = clock
        # (bucket, subject_key) -> call times, oldest first, kept for the longest window.
        self._calls: Dict[Tuple[str, Hashable], Deque[float]] = {}

    def hit(self, bucket: str, subject: Hashable) -> None:
        """Count one call, or raise TooManyRequestsError without counting it."""
        windows = self.limits[bucket]
        now = self.clock()
        key = (bucket, subject)
        calls = self._calls.setdefault(key, deque())
        longest = max(seconds for _, seconds in windows)
        while calls and calls[0] <= now - longest:
            calls.popleft()

        retry_after = 0.0
        for limit, seconds in windows:
            recent = [at for at in calls if at > now - seconds]
            if len(recent) >= limit:
                # Free again once the oldest call inside this window ages out.
                retry_after = max(retry_after, recent[-limit] + seconds - now)
        if retry_after > 0:
            raise TooManyRequestsError(retry_after)
        calls.append(now)

    def reset(self) -> None:
        self._calls.clear()


limiter = SlidingWindowLimiter(LIMITS)


def rate_limit(bucket: str):
    """A dependency that counts the current user's call to `bucket`."""
    if bucket not in LIMITS:
        raise ValueError(f"Unknown rate-limit bucket {bucket!r}")

    async def dependency(current_user=Depends(get_current_user)) -> None:
        limiter.hit(bucket, current_user.id)

    return dependency


def rate_limit_by_ip(bucket: str):
    """A dependency that counts the caller IP's call to `bucket` (for unauthenticated routes)."""
    if bucket not in LIMITS:
        raise ValueError(f"Unknown rate-limit bucket {bucket!r}")

    async def dependency(request: Request) -> None:
        ip = (client_info(request).ip or "").strip() or "unknown"
        limiter.hit(bucket, ("ip", ip))

    return dependency
