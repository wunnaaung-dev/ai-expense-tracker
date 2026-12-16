"""In-memory DuplicateChecker for demo sessions (zero Postgres writes)."""
import asyncio
from typing import Dict, List, Set

from services.dedup.hash_checker import DuplicateChecker
from services.demo.store import DemoSession


class DemoDuplicateChecker:
    """Drop-in replacement for DuplicateChecker scoped to one DemoSession."""

    def __init__(self, session: DemoSession):
        self.session = session
        self.user_id = session.user.id

    async def compute_hash(self, file_bytes: bytes) -> str:
        return await asyncio.to_thread(DuplicateChecker.compute_hash_sync, file_bytes)

    async def exists(self, file_hash: str) -> bool:
        async with self.session.lock:
            return (
                file_hash in self.session.dedup_hashes
                and file_hash not in self.session.dedup_pending
            )

    async def exists_many(self, file_hashes: List[str]) -> Set[str]:
        if not file_hashes:
            return set()
        async with self.session.lock:
            return {
                h for h in file_hashes
                if h in self.session.dedup_hashes and h not in self.session.dedup_pending
            }

    async def claim(self, file_hash: str) -> bool:
        return file_hash in await self.claim_many([file_hash])

    async def claim_many(self, file_hashes: List[str]) -> Set[str]:
        if not file_hashes:
            return set()
        claimed: Set[str] = set()
        async with self.session.lock:
            for h in file_hashes:
                if h not in self.session.dedup_hashes:
                    self.session.dedup_hashes.add(h)
                    claimed.add(h)
        return claimed

    async def release(self, file_hash: str) -> None:
        await self.release_many([file_hash])

    async def release_many(self, file_hashes: List[str]) -> None:
        if not file_hashes:
            return
        async with self.session.lock:
            for h in file_hashes:
                self.session.dedup_hashes.discard(h)
                self.session.dedup_pending.pop(h, None)

    async def mark_pending(self, record_ids: Dict[str, str]) -> None:
        if not record_ids:
            return
        async with self.session.lock:
            for file_hash, record_id in record_ids.items():
                if file_hash in self.session.dedup_hashes:
                    self.session.dedup_pending[file_hash] = record_id

    async def pending_for(self, file_hashes: List[str]) -> Dict[str, str]:
        if not file_hashes:
            return {}
        async with self.session.lock:
            return {
                h: self.session.dedup_pending[h]
                for h in file_hashes
                if h in self.session.dedup_pending
            }

    async def confirm(self, file_hashes: List[str]) -> None:
        if not file_hashes:
            return
        async with self.session.lock:
            for h in file_hashes:
                self.session.dedup_pending.pop(h, None)

    async def take_over(self, file_hash: str, record_id: str) -> bool:
        async with self.session.lock:
            if self.session.dedup_pending.get(file_hash) == record_id:
                del self.session.dedup_pending[file_hash]
                return True
            return False
