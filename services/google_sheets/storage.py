"""Expense storage in the user's spreadsheet: the business flow.

`GoogleSheetsStorage` is the orchestrator. It implements StorageStrategy, owns
the shared Google API error translation and the storage status callbacks, and
delegates the spreadsheet's structure to ColumnManager, row location to
RowManager and the rate-limit backoff to retry.

Columns are located only through Developer Metadata (resolve_columns), so
users may rename headers, reorder or add columns, sort rows and rename the tab.
Records are addressed by the UUID in the `id` column, never by row number.
"""
import logging
import uuid
from datetime import date
from typing import Any, Awaitable, Callable, List, Optional

from constants.storage_status import STATUS_NEEDS_PERMISSION
from schemas.expense import BatchResult, EntryFilter, ExpenseData
from services.google.errors import (
    SERVICE_DISABLED,
    SERVICE_DISABLED_HINT,
    GoogleApiError,
    GooglePermissionError,
)
from services.google.google_api import GoogleApi
from services.google_sheets.codec import (
    _field_value,
    _to_cell,
    _to_raw,
    parse_row as _parse_row,
)
from services.google_sheets.column_manager import ColumnManager
from services.google_sheets.layout import DATA_START, ColumnMap, grid_range
from services.google_sheets.schema import BACKFILL_FIELDS, CURRENCY_AMOUNT_FIELDS, FIELD_BY_NAME
from services.google_sheets.retry import retry_summary_read
from services.google_sheets.row_manager import RowManager, cell_range
from services.insights.summary import SummaryRow, SummaryTotals, reduce_summary
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.errors import (
    RecordNotFoundError,
    StorageRateLimitedError,
    StorageReadError,
    StorageWriteError,
    StorageWriteUncertainError,
)
from services.storage.filters import matches

logger = logging.getLogger(__name__)

StatusCallback = Callable[[str], Awaitable[None]]

# Google 403 reasons that mean "slow down", not "no access" (classified by reason, never by message text).
RATE_LIMIT_REASONS = frozenset({"rateLimitExceeded", "userRateLimitExceeded", "RATE_LIMIT_EXCEEDED"})
# Other 403s that are not the user's grant: a full Drive or a used-up quota rejects the write.
NOT_PERMISSION_REASONS = RATE_LIMIT_REASONS | {SERVICE_DISABLED, "storageQuotaExceeded", "quotaExceeded"}

# The columns GET /insights/summary reads; every other column in the row is skipped.
SUMMARY_FIELDS = ("id", "date", "type", "amount", "currency")


async def _noop_status(status: str) -> None:
    return None


class GoogleSheetsStorage(StorageStrategy):
    """Expense storage in the user's spreadsheet.

    Columns are located only through Developer Metadata (resolve_columns), so
    users may rename headers, reorder or add columns, sort rows and rename the tab.
    Records are addressed by the UUID in the `id` column, never by row number.
    """

    # What PATCH may change: every schema field except the record's id.
    UPDATABLE_FIELDS = frozenset(FIELD_BY_NAME) - {"id"}

    def __init__(
        self,
        api: GoogleApi,
        spreadsheet_id: str,
        user_id: int,
        on_status: StatusCallback = _noop_status,
    ):
        self.api = api
        self.spreadsheet_id = spreadsheet_id
        self.user_id = user_id
        self._on_status = on_status
        self._columns = ColumnManager(
            api=api,
            spreadsheet_id=spreadsheet_id,
            user_id=user_id,
            on_status=on_status,
            call=self._call,
            write=self._write,
        )
        self._rows = RowManager(api=api, spreadsheet_id=spreadsheet_id, call=self._call)

    @property
    def call_count(self) -> int:
        """Google round trips this storage has made — the save_many log's `storage_calls`.

        `getattr` because tests drive this storage with a stand-in api.
        """
        return getattr(self.api, "call_count", 0)

    # --- column resolution ------------------------------------------------------

    def invalidate_columns(self) -> None:
        self._columns.invalidate_columns()

    async def resolve_columns(self, fresh: bool = False) -> ColumnMap:
        return await self._columns.resolve_columns(fresh)

    # --- StorageStrategy ----------------------------------------------------------

    async def insert_many(self, items: List[ExpenseData]) -> List[BatchResult]:
        column_map = await self.resolve_columns(fresh=True)
        if column_map.missing(BACKFILL_FIELDS):
            column_map = await self._columns.backfill_columns(column_map)
        width = column_map.width
        records = [item.model_copy(update={"id": item.id or str(uuid.uuid4())}) for item in items]

        rows = []
        for record in records:
            cells: list[dict] = [{} for _ in range(width)]  # unmapped (user) columns stay blank
            for name, index in column_map.columns.items():
                cells[index] = _to_cell(name, _field_value(record, name))
            rows.append({"values": cells})

        await self._write(self.api.batch_update(
            self.spreadsheet_id,
            [{"appendCells": {"sheetId": column_map.sheet_id, "rows": rows, "fields": "userEnteredValue"}}],
        ))
        return [BatchResult(filename="", status="success", data=record) for record in records]

    async def get_all(self, filters: EntryFilter) -> List[ExpenseData]:
        column_map = await self.resolve_columns()
        values = await self._call(self.api.get_grid_values(
            self.spreadsheet_id,
            grid_range(column_map.sheet_id, rows=(DATA_START, None)),
        ))
        records = [
            record for row in values
            if (record := _parse_row(row, column_map.columns)) and matches(record, filters)
        ]
        records.sort(key=lambda record: record.date, reverse=True)
        return records

    async def get_one(self, record_id: str) -> ExpenseData:
        column_map = await self.resolve_columns()
        row_index = await self._rows.locate(record_id, column_map)
        values = await self._call(self.api.get_grid_values(
            self.spreadsheet_id,
            grid_range(column_map.sheet_id, rows=(row_index, row_index + 1)),
        ))
        record = _parse_row(values[0], column_map.columns) if values else None
        if record is None:
            raise RecordNotFoundError(record_id)  # id cell unreadable or the row was edited away
        return record

    async def get_summary(self, date_from: date, date_to: date) -> SummaryTotals:
        """Income/expense totals for the range: only the five columns the summary
        reads, fetched together in one batched call instead of the whole row width."""
        column_map = await self.resolve_columns()
        fields = [name for name in SUMMARY_FIELDS if name in column_map.columns]
        ranges = [
            grid_range(column_map.sheet_id, rows=(DATA_START, None),
                       cols=(column_map.columns[name], column_map.columns[name] + 1))
            for name in fields
        ]
        grids = await self._summary_values(ranges)

        # One grid per column, each trimmed to its own last cell: line them up by
        # row index — the API only trims *trailing* empties, so index i in every
        # grid is the same sheet row (padding a short grid with "" as needed).
        row_count = max((len(grid) for grid in grids), default=0)
        rows = []
        for index in range(row_count):
            cells = {
                name: (grid[index][0] if index < len(grid) and grid[index] else "")
                for name, grid in zip(fields, grids)
            }
            rows.append(SummaryRow(
                id=str(cells["id"]) if cells.get("id") not in (None, "") else None,
                date=cells.get("date", ""),
                entry_type=cells.get("type", ""),
                amount=cells.get("amount", ""),
                currency=cells.get("currency", ""),
            ))
        return reduce_summary(rows, date_from, date_to)

    async def record_url(self, record: ExpenseData) -> Optional[str]:
        """Link that opens the spreadsheet with the record's row selected."""
        if not record.id:
            return None
        column_map = await self.resolve_columns()
        row = await self._rows.locate(record.id, column_map) + 1  # 1-based, as shown in Sheets
        return (
            f"https://docs.google.com/spreadsheets/d/{self.spreadsheet_id}/edit"
            f"#gid={column_map.sheet_id}&range={row}:{row}"
        )

    # --- update / delete ----------------------------------------------------------

    async def update(self, record_id: str, changes: dict[str, Any]) -> None:
        invalid = sorted(set(changes) - self.UPDATABLE_FIELDS)
        if invalid:
            raise ValueError(f"Cannot update fields: {invalid}")

        column_map = await self.resolve_columns(fresh=True)
        row_index = await self._rows.locate(record_id, column_map)
        changes = await self._with_currency_amounts(record_id, changes, column_map, row_index)
        updates = [
            (cell_range(column_map.sheet_id, row_index, column_map.columns[name]), [[_to_raw(name, value)]])
            for name, value in changes.items()
            if name in column_map.columns  # a deleted optional column is skipped
        ]
        if updates:
            # Only the changed cells are written; the user's own columns are untouched.
            await self._write(self.api.update_grid_values(self.spreadsheet_id, updates))

    async def delete(self, record_id: str) -> None:
        column_map = await self.resolve_columns(fresh=True)
        row_index = await self._rows.locate_verified(record_id, column_map)

        await self._write(self.api.batch_update(
            self.spreadsheet_id,
            [{
                "deleteDimension": {
                    "range": {
                        "sheetId": column_map.sheet_id,
                        "dimension": "ROWS",
                        "startIndex": row_index,
                        "endIndex": row_index + 1,
                    }
                }
            }],
        ))

    async def _with_currency_amounts(
        self, record_id: str, changes: dict[str, Any], column_map: ColumnMap, row_index: int
    ) -> dict[str, Any]:
        """`changes` plus the Amount (THB/MMK/USD) cells when amount or currency changes.

        Those columns copy the amount into the column of its currency, so a new
        amount or currency rewrites all three (the old currency's cell is cleared).
        The value not being changed is read from the row only when it wasn't sent.
        """
        if not ({"amount", "currency"} & changes.keys()):
            return changes
        if not any(name in column_map.columns for name in CURRENCY_AMOUNT_FIELDS):
            return changes  # an older sheet without the per-currency columns
        amount, currency = changes.get("amount"), changes.get("currency")
        if amount is None or currency is None:
            values = await self._call(self.api.get_grid_values(
                self.spreadsheet_id,
                grid_range(column_map.sheet_id, rows=(row_index, row_index + 1)),
            ))
            current = _parse_row(values[0], column_map.columns) if values else None
            if current is None:
                raise RecordNotFoundError(record_id)
            amount = current.amount if amount is None else amount
            currency = current.currency if currency is None else currency
        derived = {
            field: (amount if currency == field_currency else None)
            for field, field_currency in CURRENCY_AMOUNT_FIELDS.items()
        }
        return {**changes, **derived}

    # --- repair ---------------------------------------------------------------------

    async def repair(self) -> ColumnMap:
        """Re-add missing required/backfill columns (or the whole tab) at the end, then resolve again."""
        return await self._columns.repair()

    # --- helpers ----------------------------------------------------------------------

    async def _summary_values(self, ranges: list[dict]) -> list[list[list]]:
        """The batched summary read, retried once when Google rate-limits it (retry.py)."""
        return await retry_summary_read(
            lambda: self._call(self.api.get_grid_values_multi(self.spreadsheet_id, ranges))
        )

    async def _call(self, awaitable: Awaitable[Any]) -> Any:
        """A read: Google failures become the typed storage errors (see _raise_domain_error)."""
        try:
            return await awaitable
        except GoogleApiError as exc:
            await self._raise_domain_error(exc, writing=False)
            raise  # anything unclassified: the catch-all answers 500 internal_error

    async def _write(self, awaitable: Awaitable[Any]) -> Any:
        """A write: as _call, but an unclassified rejection means nothing was written."""
        try:
            return await awaitable
        except GoogleApiError as exc:
            await self._raise_domain_error(exc, writing=True)
            raise StorageWriteError(str(exc)) from exc

    async def _raise_domain_error(self, exc: GoogleApiError, writing: bool) -> None:
        """Raise the typed error for this failure; return for one the caller decides."""
        if exc.status == 404:
            await self._columns.raise_missing()
        if exc.status == 429 or (exc.status == 403 and exc.error_reason in RATE_LIMIT_REASONS):
            raise StorageRateLimitedError(exc.retry_after) from exc
        if exc.status == 0 or exc.status >= 500:
            # No answer, or Google's own failure: a write may still have been applied.
            if writing:
                raise StorageWriteUncertainError(str(exc)) from exc
            raise StorageReadError(str(exc)) from exc
        if exc.error_reason == SERVICE_DISABLED:
            # Our Cloud project's fault, not the user's grant: reconsent wouldn't help.
            logger.error("Google API call for spreadsheet %s failed: %s%s", self.spreadsheet_id, exc, SERVICE_DISABLED_HINT)
            return
        if exc.status == 401 or (exc.status == 403 and exc.error_reason not in NOT_PERMISSION_REASONS):
            await self._on_status(STATUS_NEEDS_PERMISSION)
            raise GooglePermissionError(exc.reason) from exc
        if exc.status == 400:
            # Usually a grid/range that no longer exists: the cached mapping is stale.
            self.invalidate_columns()
