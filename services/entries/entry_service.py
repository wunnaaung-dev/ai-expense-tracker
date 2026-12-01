import asyncio
import logging
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Dict, List, Literal, Optional, Set, Tuple

from fastapi.exceptions import RequestValidationError
from pydantic import ValidationError

from constants.categories import CATEGORIES_BY_TYPE, DEFAULT_CATEGORY
from constants.currencies import DEFAULT_CURRENCY
from constants.payment_channels import DEFAULT_PAYMENT_CHANNEL, PAYMENT_CHANNELS
from schemas.expense import (
    BatchItemResult,
    BatchResult,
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
from services.storage.abstract_storage_strategy import StorageStrategy
from services.dedup.pending import resolve_pending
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


def _claims_of(entries: List[EntryCreate], items: Dict[int, ExpenseData], indexes) -> Dict[str, str]:
    """Every claim these items hold (slip hash and/or client_id key) -> the id each was written with."""
    claims: Dict[str, str] = {}
    for index in indexes:
        entry = entries[index]
        if entry.slip_hash:
            claims[entry.slip_hash] = items[index].id
        if entry.client_id:
            claims[_entry_key(entry)] = items[index].id
    return claims


@dataclass
class _Outcome:
    """One entry's result in request order: written, failed, a known slip, or a replayed client_id."""
    status: Literal["success", "failed", "duplicate", "replayed"]
    entry: ExpenseData
    error: Optional[str] = None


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
        for outcome in items:
            if isinstance(outcome, BaseException):
                raise outcome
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
            if item is None:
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

    async def _release_claims(self, slip_hashes: List[str]) -> None:
        """Give claims back after a failed write, so those slips can be saved again.

        A release that fails must not mask the outcome it is cleaning up: the
        hashes may stay stuck, which only ever blocks those slips.
        """
        if not slip_hashes:
            return
        try:
            await self.dedup.release_many(slip_hashes)
        except Exception:
            logger.exception(
                "Failed to release slip hashes %s after write failure; hash may be stuck",
                slip_hashes,
            )

    async def _keep_pending(self, record_ids: Dict[str, str]) -> None:
        """Keep claims after a write that may have landed, so a retry checks storage first.

        Like a failed release, a failure here must not mask the write error.
        """
        if not record_ids:
            return
        try:
            await self.dedup.mark_pending(record_ids)
        except Exception:
            logger.exception(
                "Failed to mark slip hashes %s pending after an uncertain write; they stay claimed",
                sorted(record_ids),
            )

    async def save(self, entry: EntryCreate, storage: StorageStrategy) -> EntrySaveResponse:
        """Write one reviewed entry. A retry of a `client_id` that already landed is
        answered with the stored record (`replayed`) instead of writing it twice."""
        (outcome,) = await self._write([entry], storage)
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
        """Write a batch, then log how long it took and how many Google calls it made."""
        started = time.perf_counter()
        try:
            return await self._save_many(entries, storage)
        finally:
            # Logged even when the write fails — a slow failed save is worth seeing too.
            logger.info(
                "save_many entries=%d google_calls=%d elapsed_ms=%d",
                len(entries),
                getattr(storage, "google_call_count", 0),
                int((time.perf_counter() - started) * 1000),
            )

    async def _save_many(self, entries: List[EntryCreate], storage: StorageStrategy) -> BatchSaveResponse:
        """Write several reviewed entries from one extract in a single storage call.

        Per item, in request order: a slip already saved fails alone with
        `duplicate_entry`, a `client_id` already saved succeeds as `replayed`, and
        a Notion item that failed (or may have landed) is reported on its own.
        """
        batch = []
        for outcome in await self._write(entries, storage):
            if outcome.status == "duplicate":
                batch.append(BatchItemResult(status="failed", entry=outcome.entry, error="duplicate_entry"))
            elif outcome.status == "failed":
                batch.append(BatchItemResult(status="failed", entry=outcome.entry, error=outcome.error))
            else:
                batch.append(BatchItemResult(
                    status="success",
                    entry=outcome.entry,
                    storage_url=await self._url(outcome.entry, storage),
                    replayed=outcome.status == "replayed",
                ))
        return BatchSaveResponse(results=batch)

    async def _claim_client_ids(
        self, entries: List[EntryCreate], storage: StorageStrategy
    ) -> Dict[int, ExpenseData]:
        """Claim every `client_id`; returns the entries an earlier attempt already saved.

        A claim already taken means that id was saved before (the stored record is
        replayed), unless it is pending — left by a write that may have landed — and
        storage shows it never did; then this request takes it over and writes.
        """
        keys = {index: _entry_key(entry) for index, entry in enumerate(entries) if entry.client_id}
        if not keys:
            return {}
        claimed = await self.dedup.claim_many(list(keys.values()))
        claimed |= await resolve_pending(self.dedup, storage, [key for key in keys.values() if key not in claimed])
        replayed: Dict[int, ExpenseData] = {}
        for index, key in keys.items():
            if key in claimed:
                continue
            # Gone since (deleted by the user) or still being written by a concurrent
            # request with the same id: either way nothing new is written.
            found = await storage.find_by_entry_id(str(entries[index].client_id))
            replayed[index] = found or _new_record(entries[index])
        return replayed

    async def _write(self, entries: List[EntryCreate], storage: StorageStrategy) -> List["_Outcome"]:
        """Claim, write once, and settle every claim: the shared core of save and save_many.

        Claims are taken before writing — a `client_id` (retry safety) and a slip hash
        (the same photo from two tabs) — so nothing lands twice. Every claim this
        request holds goes back when nothing landed, only the failed items' claims when
        some did, and a write that may have landed keeps its claims pending (with the
        id it was sent with) for the retry to check in storage.
        """
        replayed = await self._claim_client_ids(entries, storage)
        remaining = [index for index in range(len(entries)) if index not in replayed]

        # One statement claims every slip (all or nothing if it fails); pending claims
        # that storage shows never landed are then taken over.
        slips = [entries[index].slip_hash for index in remaining if entries[index].slip_hash]
        claimed_slips = await self.dedup.claim_many(slips) if slips else set()
        claimed_slips |= await resolve_pending(
            self.dedup, storage, [slip for slip in slips if slip not in claimed_slips]
        )
        duplicates: Set[int] = {
            index for index in remaining
            if entries[index].slip_hash and entries[index].slip_hash not in claimed_slips
        }
        # A slip that is a duplicate isn't written, so its client_id claim goes back.
        await self._release_claims([
            _entry_key(entries[index]) for index in sorted(duplicates) if entries[index].client_id
        ])

        submitted = [index for index in remaining if index not in duplicates]
        items = {index: _new_record(entries[index]) for index in submitted}
        results: Dict[int, BatchResult] = {}
        if submitted:  # every item was a duplicate or a replay: nothing to write at all
            try:
                stored = await storage.insert_many([items[index] for index in submitted])
                if len(stored) != len(submitted):
                    # A short result list would silently drop rows the client believes it sent.
                    raise StorageWriteError(
                        f"storage returned {len(stored)} results for {len(submitted)} entries"
                    )
            except StorageWriteUncertainError:
                # It may have landed: keep every claim so a retry can't save it twice.
                await self._keep_pending(_claims_of(entries, items, submitted))
                raise
            except Exception:
                # Nothing landed, so every claim this request holds goes back.
                await self._release_claims(sorted(_claims_of(entries, items, submitted)))
                raise
            results = dict(zip(submitted, stored))

            failed = [index for index in submitted if results[index].status != "success"]
            uncertain = [index for index in failed if results[index].error == WRITE_UNCERTAIN]
            # What didn't land must stay savable; what may have landed stays pending.
            await self._release_claims(sorted(_claims_of(
                entries, items, [index for index in failed if index not in uncertain]
            )))
            if uncertain:
                await self._keep_pending(_claims_of(entries, items, uncertain))
            if len(failed) == len(submitted) and not replayed:
                if uncertain:
                    raise StorageWriteUncertainError("The write may have landed")
                raise StorageWriteError(results[submitted[0]].error or "Nothing was saved")

        if self.on_saved and (replayed or any(result.status == "success" for result in results.values())):
            # A replay may follow a write whose response was lost: refresh the cache too.
            try:
                self.on_saved()
            except Exception:
                # the rows are written; a stale cache must not fail the call
                logger.exception(
                    "on_saved failed for user %s; the entries are saved but the cache may be stale",
                    self.dedup.user_id,
                )

        outcomes: List[_Outcome] = []
        for index, entry in enumerate(entries):
            if index in replayed:
                outcomes.append(_Outcome("replayed", replayed[index]))
            elif index in duplicates:
                outcomes.append(_Outcome("duplicate", _item(entry)))
            else:
                result = results[index]
                saved = result.data or items[index]
                if result.status == "success":
                    outcomes.append(_Outcome("success", saved))
                else:
                    outcomes.append(_Outcome("failed", saved, result.error))
        return outcomes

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

    async def _url(self, entry: ExpenseData, storage: StorageStrategy) -> Optional[str]:
        try:
            return await storage.record_url(entry)
        except Exception:
            return None  # the row is written; a missing link must not fail the call

    async def _with_url(self, entry: ExpenseData, storage: StorageStrategy) -> EntrySaveResponse:
        return EntrySaveResponse(entry=entry, storage_url=await self._url(entry, storage))
