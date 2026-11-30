from abc import ABC, abstractmethod
from datetime import date
from typing import Any, Dict, List, Optional
from schemas.expense import EntryFilter, ExpenseData, BatchResult
from services.insights.summary import SummaryRow, SummaryTotals, reduce_summary

class StorageStrategy(ABC):
    @abstractmethod
    async def insert_many(self, items: List[ExpenseData]) -> List[BatchResult]:
        ...

    @abstractmethod
    async def get_all(self, filters: EntryFilter) -> List[ExpenseData]:
        """Every record matching `filters`, newest first. Paging is done by the caller."""
        ...

    @abstractmethod
    async def get_one(self, record_id: str) -> ExpenseData:
        """The record with this `id`, for reading the values a PATCH merges into.

        Raises RecordNotFoundError when no record carries the id.
        """
        ...

    @abstractmethod
    async def update(self, record_id: str, changes: Dict[str, Any]) -> None:
        """Write only the named fields of one record; every other field is left alone.

        Raises RecordNotFoundError when no record carries the id.
        """
        ...

    @abstractmethod
    async def delete(self, record_id: str) -> None:
        """Remove one record. Raises RecordNotFoundError when no record carries the id."""
        ...

    async def get_summary(self, date_from: date, date_to: date) -> SummaryTotals:
        """Income/expense totals per currency over [date_from, date_to].

        The default reads the range through get_all and reduces it in memory;
        backends that can narrow the read at the source (Sheets' batched
        columns, Notion's date filter) override this. Test fakes inherit it.
        """
        records = await self.get_all(EntryFilter(date_from=date_from, date_to=date_to))
        rows = [
            SummaryRow(id=record.id, date=record.date, entry_type=record.type,
                       amount=record.amount, currency=record.currency)
            for record in records
        ]
        return reduce_summary(rows, date_from, date_to)

    async def record_url(self, record: ExpenseData) -> Optional[str]:
        """A link that opens the saved record in the user's storage, if the backend can build one."""
        return None
