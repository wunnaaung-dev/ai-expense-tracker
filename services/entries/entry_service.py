import asyncio
import logging
import time
import uuid
from typing import Callable, Dict, List, Optional, Set, Tuple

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
from services.storage.errors import RecordNotFoundError, StorageWriteError, StorageWriteUncertainError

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


def _new_record(entry) -> ExpenseData:
    """The record to write, with its id chosen up front.

    Knowing the id before the write lets a claim left pending by an uncertain
    write be checked against storage later (services/dedup/pending.py).
    """
    return _item(entry).model_copy(update={"id": str(uuid.uuid4())})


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
        try:
            await self.dedup.mark_pending(record_ids)
        except Exception:
            logger.exception(
                "Failed to mark slip hashes %s pending after an uncertain write; they stay claimed",
                sorted(record_ids),
            )

    async def save(self, entry: EntryCreate, storage: StorageStrategy) -> EntrySaveResponse:
        # Claimed before writing so the same slip saved from two tabs lands only once.
        # A claim left pending by an uncertain write is checked against storage first.
        if entry.slip_hash and not (
            await self.dedup.claim(entry.slip_hash)
            or entry.slip_hash in await resolve_pending(self.dedup, storage, [entry.slip_hash])
        ):
            raise DuplicateEntryError(entry.slip_hash)

        item = _new_record(entry)
        try:
            results = await storage.insert_many([item])
            if not results or results[0].status != "success" or results[0].data is None:
                raise StorageWriteError(results[0].error if results else "Nothing was saved")
        except StorageWriteUncertainError:
            # It may have landed: keep the claim so a retry can't save it twice.
            if entry.slip_hash:
                await self._keep_pending({entry.slip_hash: item.id})
            raise
        except Exception:
            if entry.slip_hash:
                await self._release_claims([entry.slip_hash])
            raise

        saved = results[0].data
        if self.on_saved:
            try:
                self.on_saved()
            except Exception:
                # the row is written; a stale cache must not fail the call
                logger.exception(
                    "on_saved failed for user %s; the entry is saved but the cache may be stale",
                    self.dedup.user_id,
                )
        return await self._with_url(saved, storage)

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

        One call keeps the Sheets append atomic and gives Notion one round of
        concurrent writes. A mixed Notion result is reported per item so the
        client retries only what failed — the successes already have their ids.

        Slips are claimed first, like the single-entry path: a hash already taken
        (saved from another tab) fails only its own item with `duplicate_entry`
        while the rest of the batch still lands. Every claim this request holds is
        given back when the write fails, and only the failed items' claims when
        Notion partially fails — so nothing already saved is written twice and
        everything that didn't land stays savable.
        """
        # One statement claims every slip of the batch (all or nothing if it fails).
        claimed = await self.dedup.claim_many([entry.slip_hash for entry in entries if entry.slip_hash])
        # Pending claims (left by an uncertain write) that storage shows never landed.
        claimed |= await resolve_pending(self.dedup, storage, [
            entry.slip_hash for entry in entries if entry.slip_hash and entry.slip_hash not in claimed
        ])
        # Indexes whose claim failed: that slip is already saved.
        skipped: Set[int] = {
            index for index, entry in enumerate(entries)
            if entry.slip_hash and entry.slip_hash not in claimed
        }

        # The written subset, in request order; each entry keeps its hash (or None)
        # so a result can be tied back to the claim it owns.
        submitted = [(entries[index], entries[index].slip_hash) for index in range(len(entries)) if index not in skipped]
        items = [_new_record(entry) for entry, _ in submitted]

        results: List[BatchResult] = []
        if items:  # every slip was a duplicate: nothing to write at all
            try:
                results = await storage.insert_many(items)  # raises -> 502, nothing written
                if len(results) != len(items):
                    # A short result list would silently drop rows the client believes it sent.
                    raise StorageWriteError(
                        f"storage returned {len(results)} results for {len(items)} entries"
                    )
                if all(result.status != "success" for result in results):
                    raise StorageWriteError(results[0].error or "Nothing was saved")
            except StorageWriteUncertainError:
                # It may have landed: keep every claim so a retry can't save it twice.
                await self._keep_pending({
                    slip_hash: item.id for (_, slip_hash), item in zip(submitted, items) if slip_hash
                })
                raise
            except Exception:
                # Nothing landed, so every claim this request holds goes back.
                await self._release_claims(sorted(claimed))
                raise

            # The failed items didn't land, so their slips must stay savable.
            await self._release_claims([
                slip_hash for (_, slip_hash), result in zip(submitted, results)
                if slip_hash and result.status != "success"
            ])

            if any(result.status == "success" for result in results) and self.on_saved:
                try:
                    self.on_saved()
                except Exception:
                    logger.exception(
                        "on_saved failed for user %s; the entries are saved but the cache may be stale",
                        self.dedup.user_id,
                    )

        # Per item, in request order: the skipped ones fail alone, the rest take
        # their storage result.
        outcomes = {
            index: result for index, result in zip((i for i in range(len(entries)) if i not in skipped), results)
        }
        batch = []
        for index, entry in enumerate(entries):
            result = outcomes.get(index)
            if result is None:
                # The claim failed: this slip is already saved, only this item fails.
                batch.append(
                    BatchItemResult(status="failed", entry=_item(entry), error="duplicate_entry")
                )
                continue
            saved = result.data or _item(entry)
            if result.status == "success":
                batch.append(BatchItemResult(status="success", entry=saved, storage_url=await self._url(saved, storage)))
            else:
                batch.append(BatchItemResult(status="failed", entry=saved, error=result.error))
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
