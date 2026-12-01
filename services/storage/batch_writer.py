"""Claim, write once, and settle every claim: the core shared by entry saves and import chunks.

Each item can hold two claims in `expenses_dedup`, both taken before anything is
written so nothing lands twice:

- `replay_key` (a `client_id`, retry safety): already claimed means an earlier
  attempt saved it, so the stored record is replayed and nothing is written.
- `dedup_key` (a slip hash or an import row hash): already claimed means the
  item is a duplicate and only it fails.

Every claim this request holds goes back when nothing landed, only the failed
items' claims when some did, and a write that may have landed keeps its claims
pending (with the id it was sent with) for the retry to check in storage
(services/dedup/pending.py).
"""
import logging
from dataclasses import dataclass
from typing import Callable, Dict, Iterable, List, Literal, Optional, Set

from schemas.expense import BatchResult, ExpenseData
from services.dedup.pending import resolve_pending
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.errors import WRITE_UNCERTAIN, StorageWriteError, StorageWriteUncertainError

logger = logging.getLogger(__name__)


@dataclass
class BatchItem:
    """One record to write. Its id is chosen before the write, so a pending claim can be checked later."""

    record: ExpenseData
    replay_key: Optional[str] = None
    dedup_key: Optional[str] = None


@dataclass
class WriteOutcome:
    """One item's result in request order: written, failed, a known duplicate, or a replay."""

    status: Literal["success", "failed", "duplicate", "replayed"]
    entry: ExpenseData
    error: Optional[str] = None


async def record_url_or_none(storage: StorageStrategy, entry: ExpenseData) -> Optional[str]:
    """The link to a saved record; the row is written, so a missing link never fails the call."""
    try:
        return await storage.record_url(entry)
    except Exception:
        return None


class ClaimedBatchWriter:
    def __init__(self, dedup, on_saved: Optional[Callable[[], None]] = None):
        self.dedup = dedup
        self.on_saved = on_saved

    async def write(self, items: List[BatchItem], storage: StorageStrategy) -> List[WriteOutcome]:
        replayed = await self._claim_replay_keys(items, storage)
        remaining = [index for index in range(len(items)) if index not in replayed]

        # One statement claims every dedup key (all or nothing if it fails); pending
        # claims that storage shows never landed are then taken over.
        keys = [items[index].dedup_key for index in remaining if items[index].dedup_key]
        claimed = await self.dedup.claim_many(keys) if keys else set()
        claimed |= await resolve_pending(self.dedup, storage, [key for key in keys if key not in claimed])
        duplicates: Set[int] = {
            index for index in remaining
            if items[index].dedup_key and items[index].dedup_key not in claimed
        }
        # A duplicate isn't written, so its replay claim goes back.
        await self._release([
            items[index].replay_key for index in sorted(duplicates) if items[index].replay_key
        ])

        submitted = [index for index in remaining if index not in duplicates]
        results: Dict[int, BatchResult] = {}
        if submitted:  # every item was a duplicate or a replay: nothing to write at all
            try:
                stored = await storage.insert_many([items[index].record for index in submitted])
                if len(stored) != len(submitted):
                    # A short result list would silently drop rows the client believes it sent.
                    raise StorageWriteError(
                        f"storage returned {len(stored)} results for {len(submitted)} entries"
                    )
            except StorageWriteUncertainError:
                # It may have landed: keep every claim so a retry can't save it twice.
                await self._keep_pending(_claims_of(items, submitted))
                raise
            except Exception:
                # Nothing landed, so every claim this request holds goes back.
                await self._release(sorted(_claims_of(items, submitted)))
                raise
            results = dict(zip(submitted, stored))

            failed = [index for index in submitted if results[index].status != "success"]
            uncertain = [index for index in failed if results[index].error == WRITE_UNCERTAIN]
            # What didn't land must stay savable; what may have landed stays pending.
            await self._release(sorted(_claims_of(
                items, [index for index in failed if index not in uncertain]
            )))
            if uncertain:
                await self._keep_pending(_claims_of(items, uncertain))
            if len(failed) == len(submitted) and not replayed:
                if uncertain:
                    raise StorageWriteUncertainError("The write may have landed")
                raise StorageWriteError(results[submitted[0]].error or "Nothing was saved")

        if self.on_saved and (replayed or any(result.status == "success" for result in results.values())):
            # A replay may follow a write whose response was lost: refresh the cache too.
            try:
                self.on_saved()
            except Exception:
                # the rows are written; a stale cache must not fail the call
                logger.exception(
                    "on_saved failed for user %s; the entries are saved but the cache may be stale",
                    self.dedup.user_id,
                )

        outcomes: List[WriteOutcome] = []
        for index, item in enumerate(items):
            if index in replayed:
                outcomes.append(WriteOutcome("replayed", replayed[index]))
            elif index in duplicates:
                # Never written, so it has no id.
                outcomes.append(WriteOutcome("duplicate", item.record.model_copy(update={"id": None})))
            else:
                result = results[index]
                saved = result.data or item.record
                if result.status == "success":
                    outcomes.append(WriteOutcome("success", saved))
                else:
                    outcomes.append(WriteOutcome("failed", saved, result.error))
        return outcomes

    async def _claim_replay_keys(self, items: List[BatchItem], storage: StorageStrategy) -> Dict[int, ExpenseData]:
        """Claim every replay key; returns the items an earlier attempt already saved.

        A claim already taken means that id was saved before (the stored record is
        replayed), unless it is pending — left by a write that may have landed — and
        storage shows it never did; then this request takes it over and writes.
        """
        keys = {index: item.replay_key for index, item in enumerate(items) if item.replay_key}
        if not keys:
            return {}
        claimed = await self.dedup.claim_many(list(keys.values()))
        claimed |= await resolve_pending(self.dedup, storage, [key for key in keys.values() if key not in claimed])
        replayed: Dict[int, ExpenseData] = {}
        for index, key in keys.items():
            if key in claimed:
                continue
            # Gone since (deleted by the user) or still being written by a concurrent
            # request with the same id: either way nothing new is written.
            found = await storage.find_by_entry_id(items[index].record.id)
            replayed[index] = found or items[index].record
        return replayed

    async def _release(self, keys: Iterable[str]) -> None:
        """Give claims back after a failed write, so those items can be saved again.

        A release that fails must not mask the outcome it is cleaning up: the
        hashes may stay stuck, which only ever blocks those items.
        """
        keys = list(keys)
        if not keys:
            return
        try:
            await self.dedup.release_many(keys)
        except Exception:
            logger.exception(
                "Failed to release dedup keys %s after write failure; hash may be stuck", keys,
            )

    async def _keep_pending(self, record_ids: Dict[str, str]) -> None:
        """Keep claims after a write that may have landed, so a retry checks storage first.

        Like a failed release, a failure here must not mask the write error.
        """
        if not record_ids:
            return
        try:
            await self.dedup.mark_pending(record_ids)
        except Exception:
            logger.exception(
                "Failed to mark dedup keys %s pending after an uncertain write; they stay claimed",
                sorted(record_ids),
            )


def _claims_of(items: List[BatchItem], indexes) -> Dict[str, str]:
    """Every claim these items hold (dedup and/or replay key) -> the id each was written with."""
    claims: Dict[str, str] = {}
    for index in indexes:
        item = items[index]
        if item.dedup_key:
            claims[item.dedup_key] = item.record.id
        if item.replay_key:
            claims[item.replay_key] = item.record.id
    return claims
