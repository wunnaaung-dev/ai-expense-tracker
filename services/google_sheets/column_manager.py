"""Spreadsheet structure: where the columns are and whether the layout is usable.

Resolves the tab's Developer Metadata into a `ColumnMap`, keeps the per-user
mapping cached, and upgrades, backfills and repairs the layout. Which row holds
which record is not this module's concern (see row_manager).
"""
import logging
from typing import Any, Awaitable, Callable, NoReturn, Optional

from cachetools import TTLCache

from constants.storage_status import (
    STATUS_MISSING,
    STATUS_READY,
    STATUS_SCHEMA_BROKEN,
)
from services.google.google_api import GoogleApi
from services.google_sheets.errors import (
    SheetSchemaBrokenError,
    SpreadsheetMissingError,
)
from services.google_sheets.layout import ColumnMap, columns_on, sheet_ids
from services.google_sheets.repair_requests import missing_column_requests, new_tab_requests
from services.google_sheets.schema import (
    FIELD_BY_NAME,
    META_FIELD_KEY,
    META_SCHEMA_KEY,
    META_SHEET_KEY,
    REVALIDATED_FIELDS,
    REQUIRED_FIELDS,
    SCHEMA_VERSION,
    schema_version_request,
    validation_requests,
)

logger = logging.getLogger(__name__)

# A Google call as the storage orchestrator hands it over: an awaitable plus its
# error translation (status callbacks, cache invalidation, typed failures).
ApiCall = Callable[[Awaitable[Any]], Awaitable[Any]]

# Per-process, ephemeral. Reads use it; writes always re-resolve so a column the
# user just moved can never receive another field's value.
_column_cache: TTLCache = TTLCache(maxsize=1024, ttl=300)


def clear_column_cache() -> None:
    """Drop every cached column mapping (tests start from a clean slate)."""
    _column_cache.clear()


def _schema_version(metadata: list[dict]) -> Optional[str]:
    """The spreadsheet's stamped schema version, or None when it predates stamps."""
    for meta in metadata:
        if meta.get("metadataKey") == META_SCHEMA_KEY:
            return meta.get("metadataValue")
    return None


class ColumnManager:
    """The spreadsheet's structure: column resolution, cache, upgrades and repair.

    Every Google call goes through the injected `call`/`write`, so a missing or
    forbidden spreadsheet is reported exactly the way the orchestrator reports it
    everywhere else.
    """

    def __init__(
        self,
        api: GoogleApi,
        spreadsheet_id: str,
        user_id: int,
        on_status: Callable[[str], Awaitable[None]],
        call: ApiCall,
        write: ApiCall,
    ):
        self.api = api
        self.spreadsheet_id = spreadsheet_id
        self.user_id = user_id
        self._on_status = on_status
        self._call = call
        self._write = write

    @property
    def _cache_key(self) -> tuple[int, str]:
        return (self.user_id, self.spreadsheet_id)

    def invalidate_columns(self) -> None:
        _column_cache.pop(self._cache_key, None)

    async def fetch_layout(self) -> tuple[list[int], list[dict]]:
        """Drive check + Developer Metadata for the transaction tab(s).

        Shared by resolve_columns and repair so both read the sheet the same way.
        """
        # The Sheets API still serves trashed files, so check Drive before trusting it.
        file = await self._call(self.api.get_file(self.spreadsheet_id))
        if file.get("trashed"):
            await self.raise_missing()

        metadata = await self._call(
            self.api.search_developer_metadata(
                self.spreadsheet_id, [META_SHEET_KEY, META_FIELD_KEY, META_SCHEMA_KEY]
            )
        )
        return sheet_ids(metadata), metadata

    async def resolve_columns(self, fresh: bool = False) -> ColumnMap:
        if not fresh:
            cached = _column_cache.get(self._cache_key)
            if cached is not None:
                return cached

        tab_ids, metadata = await self.fetch_layout()
        if not tab_ids:
            await self.raise_schema_broken(list(REQUIRED_FIELDS))
        if len(tab_ids) > 1:
            # A duplicated tab copies its metadata; the original has the lowest sheetId.
            logger.warning("Spreadsheet %s has %d transaction tabs; using the original", self.spreadsheet_id, len(tab_ids))

        column_map = ColumnMap(sheet_id=tab_ids[0], columns=columns_on(metadata, tab_ids[0]))
        missing = column_map.missing(REQUIRED_FIELDS)
        if missing:
            await self.raise_schema_broken(missing)

        if _schema_version(metadata) != SCHEMA_VERSION:
            # An older sheet (or one from before the stamps existed): re-apply the
            # dropdowns that changed and stamp the new version, once.
            await self._upgrade_schema(column_map)

        _column_cache[self._cache_key] = column_map
        await self._on_status(STATUS_READY)
        return column_map

    async def _upgrade_schema(self, column_map: ColumnMap) -> None:
        """Re-apply the validations that changed since this sheet was set up, then stamp it.

        Runs only for sheets whose stamped version is behind `SCHEMA_VERSION`, and
        the stamp travels in the same batch, so it happens once per bump. This
        sits on the resolve path (reads included), so a failure is logged and
        skipped rather than raised: the sheet is still readable and writable, and
        the next resolve simply tries the upgrade again.
        """
        requests = [schema_version_request()]
        for name in REVALIDATED_FIELDS:
            index = column_map.columns.get(name)
            if index is not None:
                requests.extend(validation_requests(column_map.sheet_id, FIELD_BY_NAME[name], index))
        try:
            await self._call(self.api.batch_update(self.spreadsheet_id, requests))
        except Exception:
            logger.warning(
                "Schema upgrade of spreadsheet %s failed; it will be retried on the next resolve",
                self.spreadsheet_id,
                exc_info=True,
            )

    async def repair(self) -> ColumnMap:
        """Re-add missing required/backfill columns (or the whole tab) at the end, then resolve again."""
        self.invalidate_columns()
        tab_ids, metadata = await self.fetch_layout()
        properties = await self._call(self.api.get_sheet_properties(self.spreadsheet_id))

        if not tab_ids:
            requests = new_tab_requests(properties)
        else:
            requests = missing_column_requests(tab_ids[0], columns_on(metadata, tab_ids[0]), properties)

        if requests:
            await self._call(self.api.batch_update(self.spreadsheet_id, requests))
        self.invalidate_columns()
        return await self.resolve_columns(fresh=True)

    async def backfill_columns(self, column_map: ColumnMap) -> ColumnMap:
        """Add optional columns that older sheets lack (e.g. Currency) before writing."""
        properties = await self._call(self.api.get_sheet_properties(self.spreadsheet_id))
        requests = missing_column_requests(column_map.sheet_id, column_map.columns, properties)
        await self._write(self.api.batch_update(self.spreadsheet_id, requests))
        self.invalidate_columns()
        return await self.resolve_columns(fresh=True)

    # --- failures the orchestrator reports the same way ------------------------

    async def raise_missing(self) -> NoReturn:
        """Forget the mapping, report `missing`, and raise."""
        self.invalidate_columns()
        await self._on_status(STATUS_MISSING)
        raise SpreadsheetMissingError(self.spreadsheet_id)

    async def raise_schema_broken(self, missing: list[str]) -> NoReturn:
        """Forget the mapping, report `schema_broken`, and raise."""
        self.invalidate_columns()
        await self._on_status(STATUS_SCHEMA_BROKEN)
        raise SheetSchemaBrokenError(missing)
