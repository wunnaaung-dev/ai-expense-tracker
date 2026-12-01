"""Locating the row a record lives in: find it, verify it, read its id cell.

Records are addressed by the UUID in the `id` column, never by row number, so a
lookup always reads the sheet instead of trusting a remembered index.
"""
from typing import Any, Awaitable, Callable

from services.google.google_api import GoogleApi
from services.google_sheets.layout import DATA_START, ColumnMap, grid_range
from services.storage.errors import RecordNotFoundError

# A Google call as the storage orchestrator hands it over: an awaitable plus its
# error translation (status callbacks, cache invalidation, typed failures).
ApiCall = Callable[[Awaitable[Any]], Awaitable[Any]]


def cell_range(sheet_id: int, row_index: int, column_index: int) -> dict:
    """The gridRange of a single cell."""
    return grid_range(sheet_id, rows=(row_index, row_index + 1), cols=(column_index, column_index + 1))


class RowManager:
    """Row-level reads for one user's spreadsheet, through the injected call."""

    def __init__(self, api: GoogleApi, spreadsheet_id: str, call: ApiCall):
        self.api = api
        self.spreadsheet_id = spreadsheet_id
        self._call = call

    async def locate(self, record_id: str, column_map: ColumnMap) -> int:
        """0-based row index of the record, read from the ID column only."""
        id_index = column_map.id_index
        values = await self._call(self.api.get_grid_values(
            self.spreadsheet_id,
            grid_range(column_map.sheet_id, rows=(DATA_START, None), cols=(id_index, id_index + 1)),
        ))
        for offset, row in enumerate(values):
            if row and str(row[0]) == record_id:
                return offset + 1
        raise RecordNotFoundError(record_id)

    async def locate_verified(self, record_id: str, column_map: ColumnMap) -> int:
        """Row index confirmed to still hold the record, or RecordNotFoundError.

        Rows can move between locating and deleting (sorts, inserts): re-check once.
        """
        for _ in range(2):
            row_index = await self.locate(record_id, column_map)
            if await self.id_at(column_map.sheet_id, row_index, column_map.id_index) == record_id:
                return row_index
        raise RecordNotFoundError(record_id)

    async def id_at(self, sheet_id: int, row_index: int, id_index: int) -> str | None:
        values = await self._call(
            self.api.get_grid_values(self.spreadsheet_id, cell_range(sheet_id, row_index, id_index))
        )
        return str(values[0][0]) if values and values[0] else None
