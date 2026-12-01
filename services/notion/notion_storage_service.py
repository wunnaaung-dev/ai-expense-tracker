import asyncio
import logging
import random
from datetime import date

import httpx
from cachetools import TTLCache
from notion_client import APIResponseError, AsyncClient
from notion_client.errors import APIErrorCode, HTTPResponseError, RequestTimeoutError
from typing import Awaitable, List, Callable, Dict, Any, Optional

from constants.storage_providers import NOTION_PROVIDER
from constants.storage_status import STATUS_READY, STATUS_SCHEMA_BROKEN
from services.insights.summary import SummaryRow, SummaryTotals, reduce_summary
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.errors import (
    RecordNotFoundError,
    StoragePermissionError,
    StorageRateLimitedError,
    StorageReadError,
    StorageSchemaBrokenError,
    StorageWriteError,
    StorageWriteUncertainError,
    WRITE_UNCERTAIN,
)
from services.storage.filters import matches
from schemas.expense import BatchResult, EntryFilter, ExpenseData
from services.notion.property_config import (
    BACKFILL_FIELDS,
    EXPENSE_DB_SCHEMA,
    PROPERTY_SCHEMA_BY_FIELD,
    build_properties,
    parse_notion_page,
    select_name,
)
from services.notion.schema import FIELDS_BY_NAME, NotionSchema, cell, free_name, resolve, stored_fields


NOTION_MAX_PAGE_SIZE = 100

logger = logging.getLogger(__name__)

# data_sources.retrieve()["properties"] per database, so the schema is checked
# against Notion at most every 5 minutes instead of on every request. Dropped on
# a validation error (a stale id or name) and by repair. Per process, like the
# Sheets column cache.
_properties_cache: TTLCache = TTLCache(maxsize=1024, ttl=300)


def invalidate_schema(database_id: str) -> None:
    _properties_cache.pop(_format_database_id(database_id), None)


class NoSharedNotionPageError(Exception):
    """Raised when the integration has no shared parent page to create a database under."""


# Transient statuses worth another try: rate limiting plus the gateway hiccups
# Notion documents. Anything else (400/401/404/409/...) fails immediately.
RETRYABLE_STATUSES = (429, 502, 503, 504)
# Extra attempts per page beyond the first; the item then fails for good.
MAX_INSERT_RETRIES = 3
# Never sleep longer than this, even when Retry-After says so: a batch must not
# pin one of the three write slots for minutes.
MAX_RETRY_DELAY_SECONDS = 10.0


def _retry_after(headers) -> Optional[float]:
    """The server's Retry-After in seconds, when it sent a usable one."""
    if headers is None:
        return None
    try:
        return float(headers.get("Retry-After"))
    except (TypeError, ValueError):
        return None


def _retry_delay(attempt: int, headers) -> float:
    """Seconds before retry `attempt` (0-based): the server's Retry-After when
    it sent a usable one, otherwise exponential backoff with jitter.

    The jitter keeps a batch of pages that all hit the same 429 from retrying
    in lockstep.
    """
    retry_after = _retry_after(headers)
    if retry_after is not None:
        return min(max(retry_after, 0.0), MAX_RETRY_DELAY_SECONDS)
    return 0.5 * (2 ** attempt) + random.uniform(0.0, 0.25)


async def _pause(seconds: float) -> None:
    """The sleep between retries, kept separate so tests don't really wait."""
    await asyncio.sleep(seconds)


def is_invalid_token_error(exc: APIResponseError) -> bool:
    return exc.code in {APIErrorCode.Unauthorized, APIErrorCode.RestrictedResource}


def is_not_found_error(exc: APIResponseError) -> bool:
    return exc.code == APIErrorCode.ObjectNotFound


def classify_notion_error(exc: Exception, writing: bool) -> Exception | None:
    """The typed storage error for a failed Notion call, or None to let it propagate.

    Not-found is left to each caller (it means RecordNotFoundError there).
    """
    if isinstance(exc, APIResponseError) and is_invalid_token_error(exc):
        return StoragePermissionError(str(exc), provider=NOTION_PROVIDER)
    if isinstance(exc, HTTPResponseError) and exc.status == 429:
        return StorageRateLimitedError(_retry_after(exc.headers))
    if isinstance(exc, (RequestTimeoutError, httpx.TransportError)) or (
        isinstance(exc, HTTPResponseError) and exc.status >= 500
    ):
        # No answer, or Notion's own failure: a write may still have been applied.
        return StorageWriteUncertainError(str(exc)) if writing else StorageReadError(str(exc))
    if writing and isinstance(exc, HTTPResponseError) and not (
        isinstance(exc, APIResponseError) and is_not_found_error(exc)
    ):
        return StorageWriteError(str(exc))  # rejected: nothing was written
    return None


async def _api(
    awaitable: Awaitable[Any], writing: bool = False, on_invalid: Optional[Callable[[], None]] = None,
) -> Any:
    """One Notion call, with failures translated by classify_notion_error.

    `on_invalid` runs on a validation error — usually a property id or name the
    cached schema still has but the database no longer does.
    """
    try:
        return await awaitable
    except (HTTPResponseError, RequestTimeoutError, httpx.TransportError) as exc:
        if on_invalid and isinstance(exc, APIResponseError) and exc.code == APIErrorCode.ValidationError:
            on_invalid()
        typed = classify_notion_error(exc, writing)
        if typed is None:
            raise
        raise typed from exc


def _format_database_id(database_id: str) -> str:
    raw = database_id.replace("-", "")
    if len(raw) != 32:
        return database_id
    return f"{raw[:8]}-{raw[8:12]}-{raw[12:16]}-{raw[16:20]}-{raw[20:]}"


def _same_id(a: Any, b: Any) -> bool:
    """Notion ids compared with or without dashes."""
    return bool(a) and str(a).replace("-", "").lower() == str(b or "").replace("-", "").lower()


def _summary_row(page: Dict[str, Any], schema: NotionSchema) -> SummaryRow:
    """A query result's raw Date/Amount/Type/Currency, read as stored (None where absent).

    Deliberately not parse_notion_page: the summary reads only these four
    values raw and leaves validating them to reduce_summary. Option names are
    only case-folded (Type lower, Currency upper), as parse_notion_page matches them.
    """
    entry_type = select_name(page, schema, "type")
    currency = select_name(page, schema, "currency")
    return SummaryRow(
        id=str(page["id"]) if page.get("id") else None,
        date=((cell(page, schema, "date") or {}).get("date") or {}).get("start"),
        amount=(cell(page, schema, "amount") or {}).get("number"),
        entry_type=entry_type.strip().lower() if entry_type else None,
        currency=currency.strip().upper() if currency else None,
    )


async def find_parent_page_id(client: AsyncClient) -> str:
    response = await client.search(
        filter={"property": "object", "value": "page"},
        page_size=1,
    )
    results = response.get("results", [])
    if not results:
        raise NoSharedNotionPageError(
            "No shared Notion page found. Share a page with the integration."
        )
    return str(results[0]["id"])


async def create_expense_database(client: AsyncClient, parent_page_id: str) -> str:
    db = await client.databases.create(
        parent={"type": "page_id", "page_id": parent_page_id},
        title=[{"type": "text", "text": {"content": "Expenses"}}],
        initial_data_source={"properties": EXPENSE_DB_SCHEMA},
    )
    return str(db["id"])


class NotionStorageService(StorageStrategy):
    def __init__(
        self,
        token: str,
        database_id: str,
        max_concurrent: int = 3,
        schema_map: Optional[Dict[str, Any]] = None,
        on_schema: Optional[Callable[[Dict[str, Any]], Awaitable[None]]] = None,
        on_status: Optional[Callable[[str], Awaitable[None]]] = None,
    ):
        self.client = AsyncClient(auth=token)
        self.database_id = _format_database_id(database_id)
        self._data_source_id: Optional[str] = None
        self.semaphore = asyncio.Semaphore(max_concurrent)
        # field -> property id from user_storage_config.schema_map ({} when there is
        # none, or it belongs to another database); saved back through on_schema.
        self._stored: Dict[str, str] = stored_fields(schema_map, self.database_id)
        self._on_schema = on_schema
        self._on_status = on_status
        self._schema_cache: Optional[NotionSchema] = None

    async def _call(self, awaitable: Awaitable[Any], writing: bool = False) -> Any:
        """A Notion call; a validation error drops the cached schema so the next one re-checks it."""
        return await _api(awaitable, writing, on_invalid=lambda: invalidate_schema(self.database_id))

    async def _ensure_data_source_id(self) -> str:
        if self._data_source_id is None:
            db = await _api(self.client.databases.retrieve(database_id=self.database_id))
            data_sources = db.get("data_sources", [])
            if not data_sources:
                raise RuntimeError(
                    f"No data_sources found for database {self.database_id}. "
                    "Make sure the database is shared with the integration."
                )
            self._data_source_id = str(data_sources[0]["id"])
        return self._data_source_id

    async def _properties(self, fresh: bool = False) -> Dict[str, Dict[str, Any]]:
        """The data source's properties by current name, each with its stable "id" and "type"."""
        if not fresh and (cached := _properties_cache.get(self.database_id)) is not None:
            return cached
        data_source_id = await self._ensure_data_source_id()
        data_source = await self._call(self.client.data_sources.retrieve(data_source_id=data_source_id))
        properties = data_source.get("properties") or {}
        _properties_cache[self.database_id] = properties
        return properties

    async def _schema(self) -> NotionSchema:
        """Which property holds which field (by id); saves the map when it changed.

        A required field without a property (deleted, or its type changed) is
        `schema_broken`, as on Sheets: the status is reported and Repair re-creates it.
        """
        if self._schema_cache is None:
            schema, missing = resolve(await self._properties(), self._stored)
            if missing:
                invalidate_schema(self.database_id)  # re-check as soon as the user fixes it
                if self._on_status:
                    await self._on_status(STATUS_SCHEMA_BROKEN)
                raise StorageSchemaBrokenError(missing)
            await self._save_map(schema)
            self._schema_cache = schema
        return self._schema_cache

    async def _save_map(self, schema: NotionSchema) -> None:
        if schema.ids != self._stored:
            self._stored = dict(schema.ids)
            if self._on_schema:
                await self._on_schema(schema.as_map(self.database_id))

    async def _add_properties(self, fields: List[str]) -> NotionSchema:
        """Create a property for each field (default name, suffixed if the user already uses it)."""
        current = await self._properties(fresh=True)
        names = {name: free_name(FIELDS_BY_NAME[name].default_name, current) for name in fields}
        await self._call(self.client.data_sources.update(
            data_source_id=await self._ensure_data_source_id(),
            properties={names[name]: PROPERTY_SCHEMA_BY_FIELD[name] for name in fields},
        ), writing=True)
        current = await self._properties(fresh=True)
        ids = dict(self._schema_cache.ids if self._schema_cache else self._stored)
        for name in fields:
            created = current.get(names[name]) or {}
            if created.get("id"):
                ids[name] = created["id"]
        schema = NotionSchema(
            ids=ids,
            names={p.get("id"): n for n, p in current.items() if isinstance(p, dict) and p.get("id")},
        )
        await self._save_map(schema)
        self._schema_cache = schema
        return schema

    async def _ensure_properties(self) -> NotionSchema:
        """The schema for a write: optional properties the database lacks (older databases,
        or deleted by the user) are created first, so every field has somewhere to go."""
        schema = await self._schema()
        missing = [name for name in BACKFILL_FIELDS if name not in schema.ids]
        if not missing:
            return schema
        return await self._add_properties(missing)

    async def repair(self) -> None:
        """Re-create every missing required property (Notion's schema_broken), then re-map
        and add the optional ones the database lacks (the same backfill a write does)."""
        invalidate_schema(self.database_id)
        self._schema_cache = None
        _, missing = resolve(await self._properties(fresh=True), self._stored)
        if missing:
            # Forget the dead ids so the new properties take their place in the map.
            self._stored = {k: v for k, v in self._stored.items() if k not in missing}
            self._schema_cache = NotionSchema(ids=dict(self._stored))
            await self._add_properties(missing)
            self._schema_cache = None
        await self._ensure_properties()  # raises if it is still broken
        if self._on_status:
            await self._on_status(STATUS_READY)

    async def verify_access(self) -> None:
        await self._ensure_data_source_id()

    async def _insert_one(self, item: ExpenseData, schema: NotionSchema) -> BatchResult:
        """Create one page, retrying transient failures.

        429/502/503/504 get up to `MAX_INSERT_RETRIES` more attempts (Retry-After
        respected when present); anything else fails the item at once. The
        semaphore covers the retries too, so backing off holds a write slot and
        the batch slows down with Notion instead of against it.
        """
        async with self.semaphore:
            attempt = 0
            while True:
                try:
                    page = await self.client.pages.create(
                        parent={"database_id": self.database_id},
                        properties=build_properties(item, schema),
                    )
                    # The page id is the record's id from now on (update/delete address it);
                    # the entry id chosen before the write stays in the "Sati ID" property.
                    return BatchResult(filename="", status="success", data=item.model_copy(update={"id": page.get("id")}))
                except (RequestTimeoutError, httpx.TransportError):
                    # No answer: the page may exist. The claim stays pending, never released.
                    return BatchResult(filename="", status="failed", data=item, error=WRITE_UNCERTAIN)
                except HTTPResponseError as exc:
                    if exc.status not in RETRYABLE_STATUSES or attempt >= MAX_INSERT_RETRIES:
                        # A 5xx (502/503/504 after every retry, or any other) may still
                        # have been applied; a 4xx — 429 included — was refused.
                        uncertain = exc.status >= 500
                        return BatchResult(filename="", status="failed", data=item,
                                           error=WRITE_UNCERTAIN if uncertain else str(exc))
                    delay = _retry_delay(attempt, exc.headers)
                    logger.warning(
                        "Notion page create failed with %s; retry %d/%d in %.2fs",
                        exc.status, attempt + 1, MAX_INSERT_RETRIES, delay,
                    )
                    await _pause(delay)
                    attempt += 1
                except Exception as e:
                    return BatchResult(filename="", status="failed", data=item, error=str(e))

    async def insert_many(self, items: List[ExpenseData]) -> List[BatchResult]:
        schema = await self._ensure_properties()
        tasks = [self._insert_one(item, schema) for item in items]
        results = await asyncio.gather(*tasks)
        # Partial failures stay per-item; a write where nothing landed is a storage failure,
        # and an uncertain one when any of it may have landed.
        if results and all(r.status == "failed" for r in results):
            if any(r.error == WRITE_UNCERTAIN for r in results):
                raise StorageWriteUncertainError("Notion did not confirm the write")
            raise StorageWriteError(results[0].error or "Notion write failed")
        return results

    async def find_by_entry_id(self, entry_id: str) -> Optional[ExpenseData]:
        """The page whose "Sati ID" holds this entry id, or None.

        A database without the property has never stored an entry id, so nothing
        written with one can be in it.
        """
        schema = await self._schema()
        property_id = schema.id_of("entry_id")
        if property_id is None:
            return None
        async with self.semaphore:
            response = await self._call(self.client.data_sources.query(
                data_source_id=await self._ensure_data_source_id(),
                filter={"property": property_id, "rich_text": {"equals": entry_id}},
                page_size=1,
            ))
        for page in response.get("results", []):
            record = parse_notion_page(page, schema)
            if record is not None:
                return record
        return None

    async def record_url(self, record: ExpenseData) -> Optional[str]:
        # The page is the record; without an id (a row read before ids existed) fall back to the database.
        target = record.id.replace("-", "") if record.id else self.database_id.replace("-", "")
        return f"https://www.notion.so/{target}"

    async def get_all(self, filters: EntryFilter) -> List[ExpenseData]:
        async with self.semaphore:
            data_source_id = await self._ensure_data_source_id()
            schema = await self._schema()
            date_id = schema.ids["date"]

            # Narrow what Notion sends back by date (filters take the property id);
            # `matches` below decides the rest. Type and currency are not pushed
            # down: select `equals` is case-sensitive, and option names may differ in case.
            conditions: List[Dict[str, Any]] = []
            if filters.date_from:
                conditions.append({"property": date_id, "date": {"on_or_after": filters.date_from.isoformat()}})
            if filters.date_to:
                conditions.append({"property": date_id, "date": {"on_or_before": filters.date_to.isoformat()}})

            body: Dict[str, Any] = {
                "page_size": NOTION_MAX_PAGE_SIZE,
                # Sorts take a name only: the current one, from the checked schema.
                "sorts": [{"property": schema.name_of("date"), "direction": "descending"}],
            }
            if len(conditions) == 1:
                body["filter"] = conditions[0]
            elif conditions:
                body["filter"] = {"and": conditions}

            # Totals need every match, so follow the cursor to the end.
            records: List[ExpenseData] = []
            cursor: Optional[str] = None
            while True:
                response = await self._call(self.client.data_sources.query(
                    data_source_id=data_source_id,
                    **body,
                    **({"start_cursor": cursor} if cursor else {}),
                ))
                # An unreadable page (no Date/Amount, unknown Type/Currency) is logged and skipped.
                records.extend(
                    record for page in response.get("results", [])
                    if (record := parse_notion_page(page, schema)) is not None
                )
                cursor = response.get("next_cursor")
                if not cursor:
                    break

            records = [record for record in records if matches(record, filters)]
            records.sort(key=lambda record: record.date, reverse=True)
            return records

    async def get_summary(self, date_from: date, date_to: date) -> SummaryTotals:
        """Totals for the range: one date-filtered query, following the cursor to the end.

        Pages are read raw (see _summary_row) so an unreadable value is skipped
        rather than coerced; a rate-limited read is retried once, then given up
        with StorageRateLimitedError for the route to answer 503.
        """
        async with self.semaphore:
            data_source_id = await self._ensure_data_source_id()
            schema = await self._schema()
            date_id = schema.ids["date"]
            conditions = [
                {"property": date_id, "date": {"on_or_after": date_from.isoformat()}},
                {"property": date_id, "date": {"on_or_before": date_to.isoformat()}},
            ]
            body: Dict[str, Any] = {
                "page_size": NOTION_MAX_PAGE_SIZE,
                "filter": {"and": conditions},
                # A sort keeps cursor pagination stable across pages.
                "sorts": [{"property": schema.name_of("date"), "direction": "descending"}],
            }

            rows: List[SummaryRow] = []
            cursor: Optional[str] = None
            attempt = 0
            while True:
                try:
                    response = await self.client.data_sources.query(
                        data_source_id=data_source_id,
                        **body,
                        **({"start_cursor": cursor} if cursor else {}),
                    )
                except (HTTPResponseError, RequestTimeoutError, httpx.TransportError) as exc:
                    if isinstance(exc, HTTPResponseError) and exc.status == 429:
                        if attempt >= 1:
                            raise StorageRateLimitedError(_retry_delay(attempt, exc.headers)) from exc
                        delay = _retry_delay(attempt, exc.headers)
                        logger.warning("Notion rate-limited the summary read; retrying in %.2fs", delay)
                        await _pause(delay)
                        attempt += 1
                        continue
                    if isinstance(exc, APIResponseError) and exc.code == APIErrorCode.ValidationError:
                        invalidate_schema(self.database_id)
                    typed = classify_notion_error(exc, writing=False)
                    if typed is None:
                        raise
                    raise typed from exc
                rows.extend(_summary_row(page, schema) for page in response.get("results", []))
                if not response.get("has_more"):
                    break
                cursor = response.get("next_cursor")
                if not cursor:
                    break

            return reduce_summary(rows, date_from, date_to)

    async def _owns(self, page: Dict[str, Any]) -> bool:
        """Whether the page is a row of this database (not its parent page, nor another database's row)."""
        parent = page.get("parent") or {}
        if parent.get("type") == "data_source_id":
            return _same_id(parent.get("data_source_id"), await self._ensure_data_source_id())
        if parent.get("type") == "database_id":
            return _same_id(parent.get("database_id"), self.database_id)
        return False

    async def get_one(self, record_id: str) -> ExpenseData:
        schema = await self._schema()
        async with self.semaphore:
            try:
                page = await self._call(self.client.pages.retrieve(page_id=record_id))
            except APIResponseError as exc:
                if is_not_found_error(exc):
                    raise RecordNotFoundError(record_id) from exc
                raise
        # The integration can reach any page shared with it: only this database's rows
        # are records, so a crafted id can never edit or trash the parent page.
        if page.get("in_trash") or page.get("archived") or not await self._owns(page):
            raise RecordNotFoundError(record_id)
        record = parse_notion_page(page, schema)
        if record is None:
            raise RecordNotFoundError(record_id)  # Date/Amount unreadable, as Sheets reports it
        return record

    async def update(self, record_id: str, changes: Dict[str, Any]) -> None:
        if not changes:
            return
        schema = await self._ensure_properties()
        # Each encoder reads the field it writes, so it needs the merged record,
        # not the patch. Only the properties that actually changed are sent.
        merged = (await self.get_one(record_id)).model_copy(update=changes)
        properties = build_properties(merged, schema, fields=set(changes))
        if not properties:
            # The same fields `build_properties` drops on insert (e.g. Payment
            # Channel): this database has nowhere to keep them, so nothing to write.
            logger.warning("Notion database %s has no property for %s", self.database_id, sorted(changes))
            return
        async with self.semaphore:
            try:
                await self._call(self.client.pages.update(page_id=record_id, properties=properties), writing=True)
            except APIResponseError as exc:  # only not-found is left unclassified
                raise RecordNotFoundError(record_id) from exc

    async def delete(self, record_id: str) -> None:
        # Notion has no hard delete: a trashed page drops out of every query,
        # so get_all stops returning it. get_one first: only a row of this database may be trashed.
        await self.get_one(record_id)
        async with self.semaphore:
            try:
                await self._call(self.client.pages.update(page_id=record_id, in_trash=True), writing=True)
            except APIResponseError as exc:  # only not-found is left unclassified
                raise RecordNotFoundError(record_id) from exc
