"""The import flow: preview (parse -> map -> validate) and the chunked commit.

The preview is stateless — every call re-reads the uploaded bytes — and the
commit writes one reviewed chunk of at most `MAX_COMMIT_ROWS` rows, so the
frontend drives its own progress bar and no job queue is involved.
"""
import asyncio
import logging
import uuid
from typing import Callable, Dict, List, Optional, Set, Tuple

from core.clock import today
from schemas.expense import EntryCreate, ExpenseData
from schemas.imports import (
    ImportCommitResponse,
    ImportCommitSummary,
    ImportEntryCreate,
    ImportItemResult,
    ImportMapping,
    ImportPreviewResponse,
)
from services.dedup.hash_checker import DuplicateChecker
from services.entries.entry_defaults import EntryDefaults
from services.extraction.errors import AiQuotaExceededError
from services.importer.abstract_mapping_strategy import ColumnMappingStrategy
from services.importer.errors import ImportDuplicateRowError
from services.importer.mapping import map_columns, normalize
from services.importer.parser import as_text, parse_file
from services.importer.rows import apply_dedup, build_rows, detect_date_order, prepare_rows, summarize
from services.storage.abstract_storage_strategy import StorageStrategy
from services.dedup.pending import resolve_pending
from services.storage.errors import WRITE_UNCERTAIN, StorageWriteError, StorageWriteUncertainError

logger = logging.getLogger(__name__)

# Unique category values handed to the AI per entry type, in first-seen order.
# Anything past this falls back to General with a warning rather than growing
# the request without bound.
MAX_AI_CATEGORY_VALUES = 100


def _item(entry: EntryCreate) -> ExpenseData:
    """The record an import row writes, in storage shape."""
    return ExpenseData(
        date=entry.date,
        amount=entry.amount,
        description=entry.description,
        category=entry.category,
        type=entry.type,
        payment_channel=entry.payment_channel,
        source=entry.source,
        currency=entry.currency,
    )


def _new_record(entry) -> ExpenseData:
    """The record to write, with its id chosen up front.

    Knowing the id before the write lets a claim left pending by an uncertain
    write be checked against storage later (services/dedup/pending.py).
    """
    return _item(entry).model_copy(update={"id": str(uuid.uuid4())})


class ImportService:
    """Preview an uploaded sheet, then write its reviewed rows in chunks."""

    def __init__(
        self,
        mapping_strategy: ColumnMappingStrategy,
        dedup: DuplicateChecker,
        defaults: EntryDefaults,
        on_saved: Optional[Callable[[], None]] = None,
    ):
        self.mapping_strategy = mapping_strategy
        self.dedup = dedup
        self.defaults = defaults
        # Clears the user's cached records so Insights and Dashboard reflect the import.
        self.on_saved = on_saved

    # --- preview ----------------------------------------------------------------------

    async def preview(self, data: bytes, file_name: str, mapping: ImportMapping) -> ImportPreviewResponse:
        """Parse, map and validate the upload. Never writes anything.

        The AI is used twice and both times best-effort: a failed column
        suggestion leaves the field unmapped (`mapping_source = "none"`, rows
        show missing-column errors) and a failed category classification falls
        back to General with a warning — neither turns into a 5xx.
        """
        # openpyxl and csv are CPU-bound: off the event loop, so other requests keep running.
        parsed = await asyncio.to_thread(parse_file, data, file_name, mapping)
        columns, sources, ai_missing = map_columns(parsed.headers, mapping)

        # The AI runs first so a date column it discovers still gets its order detected.
        if ai_missing:
            await self._suggest_columns(parsed, columns, sources, ai_missing)
        date_order = mapping.date_order or self._detect_date_order(parsed, columns)

        effective = mapping.model_copy(update={"columns": columns, "date_order": date_order})
        default_currency = self.defaults.currency(None)[0]
        default_channel = self.defaults.payment_channel(None)[0]

        prepared, unresolved = prepare_rows(
            parsed, effective, default_currency, default_channel, today()
        )
        ai_maps = await self._classify(unresolved)
        built = build_rows(prepared, ai_maps, effective)
        existing = await self.dedup.exists_many(
            [item.row_hash for item in built if item.row_hash is not None]
        )
        rows = apply_dedup(built, existing)

        return ImportPreviewResponse(
            file_name=file_name,
            sheets=parsed.sheets,
            sheet=parsed.sheet,
            header_row=parsed.header_row,
            headers=parsed.headers,
            mapping=effective,
            mapping_source=sources,
            value_maps=self._value_maps(mapping, prepared),
            summary=summarize(rows),
            rows=rows,
        )

    @staticmethod
    def _detect_date_order(parsed, columns) -> str:
        if "date" not in columns:
            return "DMY"
        index = columns["date"]
        return detect_date_order(
            [row.cells[index] for row in parsed.rows if index < len(row.cells)]
        )

    async def _suggest_columns(self, parsed, columns, sources, ai_missing) -> None:
        """One Gemini call for the fields no synonym found; a failure changes nothing."""
        try:
            samples = [[as_text(cell) for cell in row.cells] for row in parsed.rows[:3]]
            suggested = await self.mapping_strategy.suggest_columns(
                [header.name for header in parsed.headers], samples, ai_missing
            )
        except AiQuotaExceededError:
            raise  # a 429 says why the AI helped nowhere; a quietly degraded preview wouldn't
        except Exception:
            logger.warning("Column suggestion failed; leaving %s unmapped", list(ai_missing))
            return
        for field in ai_missing:
            index = suggested.get(field)
            if isinstance(index, int) and not isinstance(index, bool) and 0 <= index < len(parsed.headers):
                columns[field] = index
                sources[field] = "ai"

    async def _classify(self, unresolved: Dict[str, List[str]]) -> Dict[str, Dict[str, str]]:
        """One batched AI call per entry type, capped and best-effort."""
        ai_maps: Dict[str, Dict[str, str]] = {}
        for entry_type, values in unresolved.items():
            try:
                answer = await self.mapping_strategy.classify_categories(
                    values[:MAX_AI_CATEGORY_VALUES], entry_type
                )
            except AiQuotaExceededError:
                raise
            except Exception:
                logger.warning(
                    "Category classification failed for %s; %d values fall back to General",
                    entry_type, len(values),
                )
                continue
            ai_maps[entry_type] = {
                normalize(str(key)): str(value)
                for key, value in answer.items()
                if isinstance(key, str) and isinstance(value, str)
            }
        return ai_maps

    @staticmethod
    def _value_maps(mapping: ImportMapping, prepared) -> Dict[str, Dict[str, str]]:
        """The effective raw -> value maps: the user's overrides, then every value the server resolved."""
        value_maps: Dict[str, Dict[str, str]] = {
            field: dict(values) for field, values in mapping.value_maps.items()
        }
        for item in prepared:
            for (field, raw), value in item.value_outcomes.items():
                value_maps.setdefault(field, {})[raw] = value
        return value_maps

    # --- commit -----------------------------------------------------------------------

    async def commit(self, entries: List[ImportEntryCreate], storage: StorageStrategy) -> ImportCommitResponse:
        """Write one reviewed chunk. Every row hash is claimed first, so a chunk
        retried after a timeout (or a second tab) lands only once.

        Mirrors EntryService._save_many: a claim failure fails only its own item,
        a storage failure gives back every claim this request holds, and Notion's
        mixed result releases only the rows that didn't land.
        """
        hashes = [DuplicateChecker.compute_row_hash(entry, entry.occurrence) for entry in entries]
        if len(hashes) != len(set(hashes)):
            # The same hash twice would claim against itself; a client bug.
            raise ImportDuplicateRowError()

        # One statement claims the whole chunk (all or nothing if it fails).
        claimed = await self.dedup.claim_many(hashes)
        # Pending claims (left by an uncertain write) that storage shows never landed.
        claimed |= await resolve_pending(self.dedup, storage, [h for h in hashes if h not in claimed])
        skipped: Set[int] = {index for index, row_hash in enumerate(hashes) if row_hash not in claimed}

        submitted = [index for index in range(len(entries)) if index not in skipped]
        items = [_new_record(entries[index]) for index in submitted]

        results = []
        if items:  # every row was already imported: nothing to write at all
            try:
                results = await storage.insert_many(items)  # raises -> 502, nothing written
                if len(results) != len(items):
                    raise StorageWriteError(
                        f"storage returned {len(results)} results for {len(items)} entries"
                    )
                if all(result.status != "success" for result in results):
                    raise StorageWriteError(results[0].error or "Nothing was saved")
            except StorageWriteUncertainError:
                # It may have landed: keep the claims so a retried chunk can't import it twice.
                try:
                    await self.dedup.mark_pending({
                        hashes[index]: item.id for index, item in zip(submitted, items)
                    })
                except Exception:
                    logger.exception(
                        "Failed to mark import row hashes pending after an uncertain write; they stay claimed"
                    )
                raise
            except Exception:
                await self._release(sorted(claimed))
                raise

            # The rows that didn't land must stay importable; a row that may have
            # landed (Notion timeout) keeps its claim pending for the retried chunk.
            await self._release([
                hashes[index] for index, result in zip(submitted, results)
                if result.status != "success" and result.error != WRITE_UNCERTAIN
            ])
            uncertain = {
                hashes[index]: item.id for index, item, result in zip(submitted, items, results)
                if result.status != "success" and result.error == WRITE_UNCERTAIN
            }
            if uncertain:
                try:
                    await self.dedup.mark_pending(uncertain)
                except Exception:
                    logger.exception("Failed to mark import row hashes pending; they stay claimed")

            if any(result.status == "success" for result in results) and self.on_saved:
                try:
                    self.on_saved()
                except Exception:
                    logger.exception(
                        "on_saved failed for user %s; the rows are saved but the cache may be stale",
                        self.dedup.user_id,
                    )

        outcomes = dict(zip(submitted, results))
        response_items = []
        for index, entry in enumerate(entries):
            result = outcomes.get(index)
            if result is None:
                # The claim failed: this row is already imported, only it fails.
                response_items.append(
                    ImportItemResult(occurrence=entry.occurrence, status="duplicate", entry=_item(entry))
                )
                continue
            saved = result.data or _item(entry)
            if result.status == "success":
                response_items.append(
                    ImportItemResult(
                        occurrence=entry.occurrence,
                        status="success",
                        entry=saved,
                        storage_url=await self._url(saved, storage),
                    )
                )
            else:
                response_items.append(
                    ImportItemResult(
                        occurrence=entry.occurrence,
                        status="failed",
                        entry=saved,
                        error=result.error,
                    )
                )
        return ImportCommitResponse(
            results=response_items,
            summary=ImportCommitSummary(
                success=sum(1 for item in response_items if item.status == "success"),
                failed=sum(1 for item in response_items if item.status == "failed"),
                duplicate=sum(1 for item in response_items if item.status == "duplicate"),
            ),
        )

    async def _release(self, row_hashes: List[str]) -> None:
        """Give claims back after a failed write, so those rows can be imported again.

        A release that fails must not mask the outcome it is cleaning up: the
        hashes may stay stuck, which only ever blocks those rows.
        """
        if not row_hashes:
            return
        try:
            await self.dedup.release_many(row_hashes)
        except Exception:
            logger.exception(
                "Failed to release import row hashes %s after write failure; hash may be stuck",
                row_hashes,
            )

    async def _url(self, entry: ExpenseData, storage: StorageStrategy) -> Optional[str]:
        try:
            return await storage.record_url(entry)
        except Exception:
            return None  # the row is written; a missing link must not fail the call
