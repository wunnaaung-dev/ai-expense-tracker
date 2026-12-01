"""The import flow: preview (parse -> map -> validate) and the chunked commit.

The preview is stateless — every call re-reads the uploaded bytes — and the
commit writes one reviewed chunk of at most `MAX_COMMIT_ROWS` rows, so the
frontend drives its own progress bar and no job queue is involved.
"""
import asyncio
import logging
import uuid
from typing import Callable, Dict, List, Optional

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
from services.extraction.errors import (
    AiKeyInvalidError,
    AiKeyRateLimitedError,
    AiQuotaExceededError,
)
from services.importer.abstract_mapping_strategy import ColumnMappingStrategy
from services.importer.errors import ImportDuplicateRowError
from services.importer.mapping import map_columns, normalize
from services.importer.parser import as_text, parse_file
from services.importer.rows import apply_dedup, build_rows, detect_date_order, prepare_rows, summarize
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.batch_writer import BatchItem, ClaimedBatchWriter, record_url_or_none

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
        except (AiQuotaExceededError, AiKeyInvalidError, AiKeyRateLimitedError):
            raise  # a 429 (or a bad own key) says why the AI helped nowhere; a quietly degraded preview wouldn't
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
            except (AiQuotaExceededError, AiKeyInvalidError, AiKeyRateLimitedError):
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

        The claim/write/settle rules are the ones entry saves use
        (services/storage/batch_writer.py): a row already imported fails only
        itself, a storage failure gives back every claim this request holds,
        Notion's mixed result releases only the rows that didn't land, and rows
        that may have landed keep their claims pending for the retried chunk.
        """
        hashes = [DuplicateChecker.compute_row_hash(entry, entry.occurrence) for entry in entries]
        if len(hashes) != len(set(hashes)):
            # The same hash twice would claim against itself; a client bug.
            raise ImportDuplicateRowError()

        items = [BatchItem(record=_new_record(entry), dedup_key=row_hash)
                 for entry, row_hash in zip(entries, hashes)]
        outcomes = await ClaimedBatchWriter(self.dedup, self.on_saved).write(items, storage)

        response_items = []
        for entry, outcome in zip(entries, outcomes):
            if outcome.status == "duplicate":
                # The claim failed: this row is already imported, only it fails.
                response_items.append(
                    ImportItemResult(occurrence=entry.occurrence, status="duplicate", entry=outcome.entry)
                )
            elif outcome.status == "success":
                response_items.append(
                    ImportItemResult(
                        occurrence=entry.occurrence,
                        status="success",
                        entry=outcome.entry,
                        storage_url=await record_url_or_none(storage, outcome.entry),
                    )
                )
            else:
                response_items.append(
                    ImportItemResult(
                        occurrence=entry.occurrence,
                        status="failed",
                        entry=outcome.entry,
                        error=outcome.error,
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
