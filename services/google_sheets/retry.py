"""Waiting between Google calls: the rate-limit backoff and the summary read's retry."""
import asyncio
import logging
from typing import Awaitable, Callable, TypeVar

from services.google.errors import GoogleApiError
from services.storage.errors import StorageRateLimitedError

logger = logging.getLogger(__name__)

Result = TypeVar("Result")

# Never wait longer than this on a 429: one summary read must not pin the request.
MAX_RATE_LIMIT_DELAY = 10.0
# Backoff when Google sends no usable Retry-After.
DEFAULT_RATE_LIMIT_DELAY = 1.0


async def pause(seconds: float) -> None:
    """The sleep between retries, kept separate so tests don't really wait."""
    await asyncio.sleep(seconds)


def rate_limit_delay(exc: GoogleApiError) -> float:
    """Retry-After when Google sent a usable one, else the default backoff (both capped)."""
    if exc.retry_after is None:
        return DEFAULT_RATE_LIMIT_DELAY
    return min(max(exc.retry_after, 0.0), MAX_RATE_LIMIT_DELAY)


async def retry_summary_read(read: Callable[[], Awaitable[Result]]) -> Result:
    """Run `read`, retried once when the storage rate-limits it.

    `read` goes through the storage's error translation, so a 429 arrives as
    StorageRateLimitedError; a second one is re-raised for the route to answer
    503 with a Retry-After header instead of hanging.
    """
    try:
        return await read()
    except StorageRateLimitedError as exc:
        delay = min(max(exc.retry_after, 0.0), MAX_RATE_LIMIT_DELAY) if exc.retry_after is not None else DEFAULT_RATE_LIMIT_DELAY
        logger.warning("Google rate-limited the summary read; retrying in %.2fs", delay)
        await pause(delay)
    return await read()
