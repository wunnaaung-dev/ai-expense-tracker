import asyncio
import logging
import weakref
from collections import deque
from datetime import date, datetime, timedelta, timezone
from typing import Deque, Dict, List, NamedTuple, Optional, Tuple

from cachetools import TTLCache

from schemas.expense import EntryFilter, ExpenseData
from services.insights.summary import SummaryTotals
from services.storage.abstract_storage_strategy import StorageStrategy

# Ephemeral only (PRD: no long-term storage of financial data). Keyed by user id; the value
# carries the (provider, target_id) it was read from, so switching storage is a miss.
_records: TTLCache = TTLCache(maxsize=1024, ttl=300)
# The summary endpoint's own cache, keyed by (user, tag, range): the donut only
# needs "recently right", and two ranges must never serve each other's numbers.
_summaries: TTLCache = TTLCache(maxsize=1024, ttl=60)
# One fetch at a time per user; weakly held so idle users' locks are collected.
_locks: "weakref.WeakValueDictionary[int, asyncio.Lock]" = weakref.WeakValueDictionary()
# Bumped by invalidate(): a fetch that started before it must not write its result back.
_generations: Dict[int, int] = {}

# `refresh=true` is a hint, never a 429: it is served from the cache when the
# cached data is younger than this, or past this many real re-reads a minute.
REFRESH_MIN_AGE = timedelta(seconds=10)
REFRESHES_PER_MINUTE = 6
# user id -> times of the real refreshes in the last minute.
_refreshes: Dict[int, Deque[datetime]] = {}

StorageTag = Tuple[str, str]

logger = logging.getLogger(__name__)


class _Entry(NamedTuple):
    tag: StorageTag
    fetched_at: datetime
    records: List[ExpenseData]


class _SummaryEntry(NamedTuple):
    generated_at: datetime
    totals: SummaryTotals


async def get_records(
    storage: StorageStrategy, user_id: int, tag: StorageTag, refresh: bool = False
) -> Tuple[List[ExpenseData], datetime]:
    """Every record of the user (all types, currencies and dates) and when it was read."""
    # Callers always get a shallow copy: the cached list is shared across requests.
    # The ExpenseData records inside it are shared too and must never be mutated.
    requested_at = datetime.now(timezone.utc)
    if refresh:
        cached = _records.get(user_id)
        refresh = _refresh_allowed(user_id, cached.fetched_at if cached and cached.tag == tag else None)
    if not refresh:
        cached = _records.get(user_id)
        if cached is not None and cached.tag == tag:
            logger.info("[cache] HIT user=%s provider=%s", user_id, tag[0])
            return list(cached.records), cached.fetched_at
    # Local strong ref: the weakly-held lock must outlive being awaited on.
    lock = _locks.get(user_id)
    if lock is None:
        lock = asyncio.Lock()
        _locks[user_id] = lock
    # A held lock means a get_all is in flight; only its result post-dates requested_at.
    # (The clock is coarse, so fetched_at >= requested_at alone cannot tell "fetched just
    # before we asked" from "just after" — waiting for the lock is the reliable signal.)
    waited = lock.locked()
    async with lock:
        # Double-check: someone may have fetched while we waited for the lock.
        cached = _records.get(user_id)
        if cached is not None and cached.tag == tag and (
            not refresh or (waited and cached.fetched_at >= requested_at)
        ):
            logger.info("[cache] HIT user=%s provider=%s", user_id, tag[0])
            return list(cached.records), cached.fetched_at
        generation = _generations.get(user_id, 0)
        logger.info("[cache] MISS user=%s -> fetching from %s", user_id, tag[0])
        records = await storage.get_all(EntryFilter())
        fetched_at = datetime.now(timezone.utc)
        # An invalidate() during the read wins: never cache data read before it.
        if _generations.get(user_id, 0) == generation:
            _records[user_id] = _Entry(tag=tag, fetched_at=fetched_at, records=records)
        return list(records), fetched_at


async def get_summary(
    storage: StorageStrategy, user_id: int, tag: StorageTag,
    date_from: date, date_to: date, refresh: bool = False,
) -> Tuple[SummaryTotals, datetime]:
    """Per-currency totals for one range and when they were read (60-second TTL).

    Keyed by range as well as user and storage tag, and sharing the records'
    generation counter: an invalidate() during the read wins here too. The
    returned totals are shared with other cache hits and must never be mutated.
    """
    key = (user_id, tag, date_from, date_to)
    if refresh:
        cached = _summaries.get(key)
        refresh = _refresh_allowed(user_id, cached.generated_at if cached else None)
    if not refresh:
        cached = _summaries.get(key)
        if cached is not None:
            logger.info("[cache] HIT summary user=%s provider=%s %s..%s",
                        user_id, tag[0], date_from, date_to)
            return cached.totals, cached.generated_at
    generation = _generations.get(user_id, 0)
    logger.info("[cache] MISS summary user=%s -> fetching from %s", user_id, tag[0])
    totals = await storage.get_summary(date_from, date_to)
    generated_at = datetime.now(timezone.utc)
    if _generations.get(user_id, 0) == generation:
        _summaries[key] = _SummaryEntry(generated_at=generated_at, totals=totals)
    return totals, generated_at


def _refresh_allowed(user_id: int, cached_at: Optional[datetime]) -> bool:
    """Whether a `refresh=true` really re-reads storage; counts it when it does.

    Nothing cached means there is nothing to fall back on, so that read always
    happens (and isn't counted: it is a plain miss).
    """
    if cached_at is None:
        return True
    now = datetime.now(timezone.utc)
    if now - cached_at < REFRESH_MIN_AGE:
        return False
    recent = _refreshes.setdefault(user_id, deque())
    while recent and recent[0] <= now - timedelta(minutes=1):
        recent.popleft()
    if len(recent) >= REFRESHES_PER_MINUTE:
        logger.info("[cache] refresh throttled user=%s", user_id)
        return False
    recent.append(now)
    return True


def invalidate(user_id: int) -> None:
    _records.pop(user_id, None)
    # Summaries are keyed by (user, tag, range), so drop the user's entries by scan.
    for key in [key for key in _summaries if key[0] == user_id]:
        _summaries.pop(key, None)
    _generations[user_id] = _generations.get(user_id, 0) + 1


def clear() -> None:
    _records.clear()
    _summaries.clear()
    _generations.clear()
    _locks.clear()
    _refreshes.clear()
