import asyncio
import logging
import time
import uuid
from typing import Callable, List, Optional, Set, Tuple

from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from constants.categories import CATEGORIES_BY_TYPE, DEFAULT_CATEGORY
from constants.currencies import DEFAULT_CURRENCY
from constants.payment_channels import DEFAULT_PAYMENT_CHANNEL, PAYMENT_CHANNELS
from schemas.expense import (
    BatchItemResult,
    BatchSaveResponse,
    EntryCreate,
    EntryDraft,
    EntrySaveResponse,
    EntryUpdate,
    ExpenseData,
    EntryType,
    ExtractMode,
    ExtractResponse,
    FileExtractResult,
)
from services.dedup.hash_checker import DuplicateChecker
from services.entries.entry_defaults import EntryDefaults
from services.entries.errors import DuplicateEntryError
from services.extraction.abstract_audio_extraction_strategy import AudioExtractionStrategy
from services.extraction.abstract_image_extraction_strategy import ImageExtractionStrategy
from services.extraction.abstract_text_extraction_strategy import TextExtractionStrategy
from services.extraction.errors import TrialExhaustedError
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.batch_writer import BatchItem, ClaimedBatchWriter, record_url_or_none
from services.storage.errors import (
    WRITE_UNCERTAIN,
    RecordNotFoundError,
    StorageWriteError,
    StorageWriteUncertainError,
)

logger = logging.getLogger(__name__)


def _voice_line(transcript: str, duration_seconds: Optional[int]) -> str:
    parts = ["Voice note"]
    if duration_seconds is not None:
        minutes, seconds = divmod(max(0, int(duration_seconds)), 60)
        parts.append(f"{minutes}:{seconds:02d}")
    if transcript:
        parts.append(f"“{transcript}”")
    return " · ".join(parts)


def _item(entry: EntryCreate) -> ExpenseData:
    """The record an EntryCreate writes, in storage shape."""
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


def _new_record(entry: EntryCreate) -> ExpenseData:
    """The record to write, with its id chosen up front: the client's `client_id`, else a new one.

    Knowing the id before the write lets a claim left pending by an uncertain
    write be checked against storage later (services/dedup/pending.py).
    """
    record_id = str(entry.client_id) if entry.client_id else str(uuid.uuid4())
    return _item(entry).model_copy(update={"id": record_id})


def _entry_key(entry: EntryCreate) -> str:
    """The dedup claim for a `client_id`; prefixed so it never collides with a slip or row hash."""
    return f"entry:{entry.client_id}"


def _batch_item(entry: EntryCreate) -> BatchItem:
    """The write of one entry: a `client_id` claim (replay) and/or a slip claim (duplicate)."""
    return BatchItem(
        record=_new_record(entry),
        replay_key=_entry_key(entry) if entry.client_id else None,
        dedup_key=entry.slip_hash,
    )


def _as_complete_entry(entry: ExpenseData) -> dict:
    """The merged record in the shape EntryCreate validates.

    Storage can legitimately hold no channel or source (Notion keeps neither) or a
    free-text channel from before the Cash/Bank dropdown (older Sheets rows). Neither
    takes part in any rule, so a permitted value stands in for them — and nothing built
    here is ever written back.
    """
    return {
        "type": entry.type,
        "amount": entry.amount,
        "currency": entry.currency or DEFAULT_CURRENCY,
        "date": entry.date,
        "category": entry.category,
        "description": entry.description,
        "payment_channel": (
            entry.payment_channel if entry.payment_channel in PAYMENT_CHANNELS else DEFAULT_PAYMENT_CHANNEL
        ),
        "source": entry.source or "manual",
    }


def _validate_as_entry(entry: ExpenseData) -> None:
    """Raise 422 unless the merged record would be acceptable as a newly saved entry."""
    try:
        EntryCreate(**_as_complete_entry(entry))
    except ValidationError as exc:
        # FastAPI only maps a ValidationError raised while parsing the request, so one
        # raised inside the endpoint has to be handed back as a request error itself.
        raise RequestValidationError(exc.errors()) from exc


class EntryService:
    """Two-step entry flow: extract returns a draft and never writes; save writes the reviewed entry."""

    def __init__(
        self,
        image_extraction: ImageExtractionStrategy,
        text_extraction: TextExtractionStrategy,
        audio_extraction: AudioExtractionStrategy,
        dedup: DuplicateChecker,
        defaults: EntryDefaults,
        on_saved: Optional[Callable[[], None]] = None,
    ):
        self.image_extraction = image_extraction
        self.text_extraction = text_extraction
        self.audio_extraction = audio_extraction
        self.dedup = dedup
        self.defaults = defaults
        # Clears the user's cached records so Insights and Dashboard reflect a change.
        self.on_saved = on_saved

    # --- extract ----------------------------------------------------------------------

    async def extract_text(self, entry_type: EntryType, text: str) -> ExtractResponse:
        items = await self.text_extraction.extract_from_text(text, entry_type)
        return self._response(items, entry_type, "text", f"“{text.strip()}”")

    async def extract_slip(
        self, entry_type: EntryType, image_bytes: bytes, mime_type: str, filename: str
    ) -> ExtractResponse:
        """One photo; kept for callers that only ever send a single slip."""
        return await self.extract_slips(entry_type, [(image_bytes, mime_type, filename)])

    async def extract_slips(
        self, entry_type: EntryType, images: List[Tuple[bytes, str, str]]
    ) -> ExtractResponse:
        """Every photo of the request, in order: one draft per readable slip.

        A photo already saved — or repeated within this same request — is
        reported as a per-file duplicate and never reaches Gemini; an unreadable
        photo is reported per-file as such. The aggregate `status` keeps the
        single-photo meaning: `draft` when anything drafted, `duplicate` only
        when every photo was one, otherwise `unreadable`. Extract still writes
        nothing: each draft carries its own `slip_hash` for the client to save.
        """
        seen: Set[str] = set()
        statuses: List[Optional[FileExtractResult]] = [None] * len(images)
        # (index, hash, bytes, mime, filename) for the photos that need Gemini.
        to_extract: List[Tuple[int, str, bytes, str, str]] = []

        started = time.perf_counter()
        for index, (image_bytes, mime_type, filename) in enumerate(images):
            slip_hash = await self.dedup.compute_hash(image_bytes)
            if slip_hash in seen or await self.dedup.exists(slip_hash):
                statuses[index] = FileExtractResult(filename=filename, status="duplicate")
            else:
                seen.add(slip_hash)
                to_extract.append((index, slip_hash, image_bytes, mime_type, filename))
        dedup_ms = int((time.perf_counter() - started) * 1000)

        # Gemini runs concurrently, so N photos cost about the wall time of one.
        # return_exceptions keeps every task awaited; the first failure in request
        # order still fails the whole request once they have all finished.
        gather_started = time.perf_counter()
        items = await asyncio.gather(
            *(
                self.image_extraction.extract(image_bytes, mime_type, entry_type)
                for _, _, image_bytes, mime_type, _ in to_extract
            ),
            return_exceptions=True,
        )
        # A photo past the user's free slip reads is reported per file; the others
        # still draft. Only when no photo got a read does the request fail (402).
        exhausted = [item for item in items if isinstance(item, TrialExhaustedError)]
        for outcome in items:
            if isinstance(outcome, BaseException) and not isinstance(outcome, TrialExhaustedError):
                raise outcome
        if exhausted and len(exhausted) == len(items):
            raise exhausted[0]
        # One line per request: where the wall time went. Sizes only — never bytes or content.
        logger.info(
            "extract_slips photos=%d dedup_ms=%d gather_ms=%d total_ms=%d",
            len(images),
            dedup_ms,
            int((time.perf_counter() - gather_started) * 1000),
            int((time.perf_counter() - started) * 1000),
        )

        drafts: List[EntryDraft] = []
        for (index, slip_hash, _, _, filename), item in zip(to_extract, items):
            if isinstance(item, TrialExhaustedError):
                statuses[index] = FileExtractResult(filename=filename, status="trial_exhausted")
            elif item is None:
                statuses[index] = FileExtractResult(filename=filename, status="unreadable")
            else:
                statuses[index] = FileExtractResult(filename=filename, status="draft")
                drafts.append(self._draft(item, entry_type, "slip", filename, slip_hash))

        files = [status for status in statuses if status is not None]
        if drafts:
            return ExtractResponse(status="draft", drafts=drafts, files=files)
        if images and all(result.status == "duplicate" for result in files):
            return ExtractResponse(status="duplicate", files=files)
        return ExtractResponse(status="unreadable", mode="slip", files=files)

    async def extract_voice(
        self, entry_type: EntryType, audio_bytes: bytes, mime_type: str, duration_seconds: Optional[int]
    ) -> ExtractResponse:
        items, transcript = await self.audio_extraction.extract_from_audio(audio_bytes, mime_type, entry_type)
        return self._response(items, entry_type, "voice", _voice_line(transcript, duration_seconds))

    def _response(
        self,
        items: List[ExpenseData],
        entry_type: EntryType,
        mode: ExtractMode,
        source_line: str,
    ) -> ExtractResponse:
        if not items:
            return ExtractResponse(status="unreadable", mode=mode)
        drafts = [self._draft(item, entry_type, mode, source_line) for item in items]
        return ExtractResponse(status="draft", drafts=drafts)

    def _draft(
        self,
        item: ExpenseData,
        entry_type: EntryType,
        mode: ExtractMode,
        source_line: str,
        slip_hash: Optional[str] = None,
    ) -> EntryDraft:
        """One draft: the item's own values, with the user's defaults for what it lacked."""
        currency, currency_source = self.defaults.currency(item.currency)
        channel, channel_source = self.defaults.payment_channel(item.payment_channel)
        categories = CATEGORIES_BY_TYPE[entry_type]
        return EntryDraft(
            type=entry_type,
            amount=item.amount,
            currency=currency,
            currency_source=currency_source,
            date=item.date,
            category=item.category if item.category in categories else DEFAULT_CATEGORY,
            description=item.description.strip(),
            payment_channel=channel,
            payment_channel_source=channel_source,
            source=mode,
            source_line=source_line,
            slip_hash=slip_hash,
        )

    # --- save -------------------------------------------------------------------------

    def _writer(self) -> ClaimedBatchWriter:
        return ClaimedBatchWriter(self.dedup, self.on_saved)

    async def save(self, entry: EntryCreate, storage: StorageStrategy) -> EntrySaveResponse:
        """Write one reviewed entry. A retry of a `client_id` that already landed is
        answered with the stored record (`replayed`) instead of writing it twice."""
        (outcome,) = await self._writer().write([_batch_item(entry)], storage)
        if outcome.status == "duplicate":
            raise DuplicateEntryError(entry.slip_hash)
        if outcome.status == "failed":
            if outcome.error == WRITE_UNCERTAIN:
                raise StorageWriteUncertainError("The write may have landed")
            raise StorageWriteError(outcome.error or "Nothing was saved")
        response = await self._with_url(outcome.entry, storage)
        response.replayed = outcome.status == "replayed"
        return response

    async def save_many(self, entries: List[EntryCreate], storage: StorageStrategy) -> BatchSaveResponse:
        """Write a batch, then log how long it took and how many storage calls it made."""
        started = time.perf_counter()
        try:
            return await self._save_many(entries, storage)
        finally:
            # Logged even when the write fails — a slow failed save is worth seeing too.
            logger.info(
                "save_many entries=%d storage_calls=%d elapsed_ms=%d",
                len(entries),
                storage.call_count,
                int((time.perf_counter() - started) * 1000),
            )

    async def _save_many(self, entries: List[EntryCreate], storage: StorageStrategy) -> BatchSaveResponse:
        """Write several reviewed entries from one extract in a single storage call.

        Per item, in request order: a slip already saved fails alone with
        `duplicate_entry`, a `client_id` already saved succeeds as `replayed`, and
        a Notion item that failed (or may have landed) is reported on its own.
        """
        batch = []
        outcomes = await self._writer().write([_batch_item(entry) for entry in entries], storage)
        for outcome in outcomes:
            if outcome.status == "duplicate":
                batch.append(BatchItemResult(status="failed", entry=outcome.entry, error="duplicate_entry"))
            elif outcome.status == "failed":
                batch.append(BatchItemResult(status="failed", entry=outcome.entry, error=outcome.error))
            else:
                batch.append(BatchItemResult(
                    status="success",
                    entry=outcome.entry,
                    storage_url=await record_url_or_none(storage, outcome.entry),
                    replayed=outcome.status == "replayed",
                ))
        return BatchSaveResponse(results=batch)

    # --- update / delete --------------------------------------------------------------

    async def update(
        self, record_id: str, patch: EntryUpdate, storage: StorageStrategy, entry_type: EntryType
    ) -> EntrySaveResponse:
        """Change only the fields the client sent; the record must stay a valid entry.

        The record must already be of `entry_type` — an expense only exists under
        `/expense/{id}` and an income only under `/income/{id}`, so a record on the
        other side of that line is simply not found.
        """
        existing = await self._get_as(record_id, storage, entry_type)
        changes = patch.model_dump(exclude_unset=True)
        if not changes:
            return await self._with_url(existing, storage)  # nothing sent, so nothing written

        merged = existing.model_copy(update=changes)
        _validate_as_entry(merged)

        if {"amount", "currency"} & changes.keys():
            # Send both: Sheets rewrites its per-currency amount columns from the pair.
            changes = {**changes, "amount": merged.amount, "currency": merged.currency}
        await storage.update(record_id, changes)
        if self.on_saved:
            self.on_saved()
        return await self._with_url(merged, storage)

    async def delete(self, record_id: str, storage: StorageStrategy, entry_type: EntryType) -> None:
        await self._get_as(record_id, storage, entry_type)  # 404 when unknown or the other type
        await storage.delete(record_id)
        if self.on_saved:
            self.on_saved()

    async def _get_as(self, record_id: str, storage: StorageStrategy, entry_type: EntryType) -> ExpenseData:
        """Fetch one record that must carry `entry_type`; 404 (`RecordNotFoundError`) otherwise."""
        existing = await storage.get_one(record_id)  # 404 when nothing carries the id
        if existing.type != entry_type:
            raise RecordNotFoundError(record_id)
        return existing

    async def _with_url(self, entry: ExpenseData, storage: StorageStrategy) -> EntrySaveResponse:
        return EntrySaveResponse(entry=entry, storage_url=await record_url_or_none(storage, entry))
