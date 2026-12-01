from abc import ABC, abstractmethod
from datetime import date
from typing import Any, Dict, List, Optional
from schemas.expense import EntryFilter, ExpenseData, BatchResult
from services.storage.errors import RecordNotFoundError
from services.insights.summary import SummaryRow, SummaryTotals, reduce_summary

class StorageStrategy(ABC):
    # Round trips to the provider this instance made (save_many logs it); backends
    # that count override it, everything else reports 0.
    call_count: int = 0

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

    async def find_by_entry_id(self, entry_id: str) -> Optional[ExpenseData]:
        """The record written with this entry id (the id chosen before the write), or None.

        Settles retries: a pending claim or a replayed `client_id` asks whether that
        write landed. Where the entry id is the record id (Sheets, test fakes) this is
        get_one; Notion keeps it in its own property and overrides this.
        """
        try:
            return await self.get_one(entry_id)
        except RecordNotFoundError:
            return None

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
