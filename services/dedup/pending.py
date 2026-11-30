"""Settle claims left pending by a write that may have landed (503 storage_write_uncertain)."""
import logging
from typing import Iterable, Set

from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.errors import RecordNotFoundError

logger = logging.getLogger(__name__)


async def resolve_pending(dedup, storage: StorageStrategy, conflicts: Iterable[str]) -> Set[str]:
    """The conflicting hashes this request may write after all.

    For each pending claim, storage is asked for the record it was sent with:
    found means it landed, so the claim is confirmed and stays a duplicate; not
    found means it never landed, so this request takes the claim over. Any other
    storage error propagates (a typed 5xx) and the claim stays pending.
    """
    conflicts = list(conflicts)
    if not conflicts:
        return set()  # the usual case: every claim succeeded, no query
    pending = await dedup.pending_for(conflicts)
    taken: Set[str] = set()
    landed = []
    for file_hash, record_id in pending.items():
        try:
            await storage.get_one(record_id)
        except RecordNotFoundError:
            if await dedup.take_over(file_hash, record_id):
                taken.add(file_hash)
            continue
        landed.append(file_hash)
    await dedup.confirm(landed)
    if pending:
        logger.info("Resolved %d pending claim(s) for user %s: %d landed, %d retaken",
                    len(pending), dedup.user_id, len(landed), len(taken))
    return taken
