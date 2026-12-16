"""In-memory StorageStrategy backed by one visitor's DemoSession."""
import uuid
from typing import Any, Dict, List

from core.config import settings
from schemas.expense import BatchResult, EntryFilter, ExpenseData
from services.demo.errors import DemoRecordLimitError
from services.demo.store import DemoSession
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.errors import RecordNotFoundError
from services.storage.filters import matches


class DemoStorage(StorageStrategy):
    """Per-session in-memory ledger implementing StorageStrategy."""

    def __init__(self, session: DemoSession, max_records: int | None = None):
        self.session = session
        self.max_records = settings.demo_max_records if max_records is None else max_records
        self.call_count = 0

    async def insert_many(self, items: List[ExpenseData]) -> List[BatchResult]:
        if not items:
            return []
        async with self.session.lock:
            if len(self.session.records) + len(items) > self.max_records:
                raise DemoRecordLimitError(self.max_records)
            results: List[BatchResult] = []
            for item in items:
                record_id = item.id or str(uuid.uuid4())
                saved = item.model_copy(update={"id": record_id})
                self.session.seq += 1
                self.session.records[record_id] = (self.session.seq, saved)
                results.append(BatchResult(filename="", status="success", data=saved.model_copy()))
            self.call_count += 1
            return results

    async def get_all(self, filters: EntryFilter) -> List[ExpenseData]:
        async with self.session.lock:
            entries = list(self.session.records.values())
        self.call_count += 1
        matched = [
            (seq, record.model_copy())
            for seq, record in entries
            if matches(record, filters)
        ]
        # Newest date first; ties broken by most recently added.
        matched.sort(key=lambda pair: (pair[1].date, pair[0]), reverse=True)
        return [record for _, record in matched]

    async def get_one(self, record_id: str) -> ExpenseData:
        async with self.session.lock:
            found = self.session.records.get(record_id)
        if found is None:
            raise RecordNotFoundError(record_id)
        return found[1].model_copy()

    async def update(self, record_id: str, changes: Dict[str, Any]) -> None:
        async with self.session.lock:
            found = self.session.records.get(record_id)
            if found is None:
                raise RecordNotFoundError(record_id)
            seq, existing = found
            self.session.records[record_id] = (seq, existing.model_copy(update=changes))
            self.call_count += 1

    async def delete(self, record_id: str) -> None:
        async with self.session.lock:
            if record_id not in self.session.records:
                raise RecordNotFoundError(record_id)
            del self.session.records[record_id]
            self.call_count += 1
