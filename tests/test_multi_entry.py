"""One entry can describe several expenses: every one of them must survive
extraction, the review contract (`drafts`), and the batch save."""

import json
import uuid
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from core.dependencies import get_entry_service, get_storage_service, get_storage_tag
from core.security import get_current_user
from main import app
from schemas.expense import BatchResult, EntryBatchCreate, EntryCreate
from services.extraction.gemini_extractor import GeminiExtractor
from services.storage.errors import StorageWriteError

from tests.test_entries import CountingStorage, FakeDedup, FakeExtractor, entry_service, expense
from tests.test_expense_schema import RecordingStorage

# The reported bug: three expenses in one comma-separated Burmese line.
TEXT = "ကားခ ၂၀၀, ထမင်းစား ၁၀၀၀၀, ဆေးလိပ် သောက် ၁၀၀၀"

THREE_ITEMS = {"entries": [
    {"date": "2026-11-12", "amount": 200, "description": "ကားခ",
     "category": "Transportation", "currency": None, "payment_channel": None},
    {"date": "2026-11-12", "amount": 10000, "description": "ထမင်းစား",
     "category": "Food", "currency": None, "payment_channel": None},
    {"date": "2026-11-12", "amount": 1000, "description": "ဆေးလိပ် သောက်",
     "category": "General", "currency": None, "payment_channel": None},
]}


def extractor_returning(payload) -> GeminiExtractor:
    """A GeminiExtractor whose model call returns exactly this JSON."""
    extractor = GeminiExtractor.__new__(GeminiExtractor)
    text = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    extractor._generate = lambda contents, schema: SimpleNamespace(text=text)
    return extractor


# --- extraction ----------------------------------------------------------------------

async def test_text_returns_every_expense_in_the_line():
    items = await extractor_returning(THREE_ITEMS).extract_from_text(TEXT, "expense")
    assert [(item.amount, item.description) for item in items] == [
        (200.0, "ကားခ"),
        (10000.0, "ထမင်းစား"),
        (1000.0, "ဆေးလိပ် သောက်"),
    ]


async def test_model_ignoring_the_array_format_still_yields_one():
    # The single-object shape the prompt used to demand.
    single = {"date": "2026-11-12", "amount": 18, "description": "garlic", "category": "General"}
    items = await extractor_returning(single).extract_from_text("garlic 18", "expense")
    assert [item.amount for item in items] == [18.0]


async def test_one_broken_item_does_not_cost_the_rest(caplog):
    payload = {"entries": [
        THREE_ITEMS["entries"][0],
        {"date": "nope", "amount": "n/a", "description": "broken"},
        THREE_ITEMS["entries"][2],
    ]}
    items = await extractor_returning(payload).extract_from_text(TEXT, "expense")
    assert [item.amount for item in items] == [200.0, 1000.0]
    assert "Dropping unparseable extracted item" in caplog.text


async def test_no_amounts_is_an_empty_list():
    items = await extractor_returning({"entries": []}).extract_from_text("hello", "expense")
    assert items == []


async def test_a_bare_list_is_accepted():
    items = await extractor_returning(THREE_ITEMS["entries"]).extract_from_text(TEXT, "expense")
    assert len(items) == 3


async def test_voice_returns_every_expense_plus_the_transcript():
    payload = {"is_valid": True, "transcript": "ကားခ ၂၀၀ ထမင်းစား ၁၀၀၀၀",
               "entries": THREE_ITEMS["entries"]}
    items, transcript = await extractor_returning(payload).extract_from_audio(b"a", "audio/webm", "expense")
    assert [item.amount for item in items] == [200.0, 10000.0, 1000.0]
    assert transcript.startswith("ကားခ")


async def test_voice_still_accepts_the_old_single_entry_shape():
    payload = {"is_valid": True, "transcript": "lunch 120", "entry": THREE_ITEMS["entries"][1]}
    items, transcript = await extractor_returning(payload).extract_from_audio(b"a", "audio/webm", "expense")
    assert [item.amount for item in items] == [10000.0]
    assert transcript == "lunch 120"


async def test_silent_audio_yields_nothing():
    payload = {"is_valid": False, "transcript": "noise"}
    items, transcript = await extractor_returning(payload).extract_from_audio(b"a", "audio/webm", "expense")
    assert (items, transcript) == ([], "noise")


# --- review drafts --------------------------------------------------------------------

async def test_one_draft_per_expense_with_shared_source_line():
    three = [
        expense("ကားခ", amount=200),
        expense("ထမင်းစား", amount=10000, category="Food"),
        expense("ဆေးလိပ်", amount=1000),
    ]
    service, db, _ = entry_service(FakeExtractor(three), currency="MMK")

    response = await service.extract_text("expense", TEXT)

    assert response.status == "draft"
    assert [draft.amount for draft in response.drafts] == [200, 10000, 1000]
    assert [draft.category for draft in response.drafts] == ["General", "Food", "General"]
    # Every draft shows the line it came from and the user's default currency.
    assert all(draft.source_line == f"“{TEXT}”" for draft in response.drafts)
    assert all((draft.currency, draft.currency_source) == ("MMK", "default") for draft in response.drafts)
    assert db.commits == 0  # extract still never writes


# --- batch request schema ---------------------------------------------------------------

def test_batch_refuses_an_empty_list():
    with pytest.raises(ValidationError):
        EntryBatchCreate(entries=[])


def test_batch_accepts_slip_hashes():
    # The batch claims each hash itself, so slips may ride along with text entries.
    slip = EntryCreate(
        type="expense", amount=120, currency="THB", date=date(2026, 11, 12),
        category="Food", payment_channel="Cash", source="slip", slip_hash="abc123",
    )
    EntryBatchCreate(entries=[slip])


def test_batch_refuses_the_same_slip_hash_twice():
    # One hash is one photo: sending it twice would claim against itself.
    fields = dict(type="expense", amount=120, currency="THB", date=date(2026, 11, 12),
                  category="Food", payment_channel="Cash", source="slip", slip_hash="abc123")
    with pytest.raises(ValidationError):
        EntryBatchCreate(entries=[EntryCreate(**fields), EntryCreate(**{**fields, "amount": 99})])


# --- save_many --------------------------------------------------------------------------

def batch_entries() -> list:
    return [
        EntryCreate(type="expense", amount=200, currency="MMK", date=date(2026, 11, 12),
                    category="Transportation", description="ကားခ", payment_channel="Cash", source="text"),
        EntryCreate(type="expense", amount=10000, currency="MMK", date=date(2026, 11, 12),
                    category="Food", description="ထမင်းစား", payment_channel="Cash", source="text"),
        EntryCreate(type="expense", amount=1000, currency="MMK", date=date(2026, 11, 12),
                    category="General", description="ဆေးလိပ်", payment_channel="Cash", source="text"),
    ]


class LinkStorage(RecordingStorage):
    async def record_url(self, record):
        return f"https://sheet/{record.id}"


class AllFailStorage(RecordingStorage):
    async def insert_many(self, items):
        return [BatchResult(filename="", status="failed", data=item, error="backend down") for item in items]


class ShortStorage(RecordingStorage):
    """A storage bug: fewer results than entries sent."""
    async def insert_many(self, items):
        return (await super().insert_many(items))[:1]


class MixedStorage(RecordingStorage):
    """Notion-style: the middle item fails, the rest land."""
    async def insert_many(self, items):
        results = []
        for index, item in enumerate(items):
            if index == 1:
                results.append(BatchResult(filename="", status="failed", data=item, error="notion said no"))
            else:
                stored = item.model_copy(update={"id": str(uuid.uuid4())})
                self.saved.append(stored)
                results.append(BatchResult(filename="", status="success", data=stored))
        return results


class CountingHook:
    def __init__(self):
        self.calls = 0

    def __call__(self):
        self.calls += 1


async def test_batch_saves_every_entry_in_order():
    hook = CountingHook()
    service, _, _ = entry_service(FakeExtractor(None), on_saved=hook)
    storage = LinkStorage()

    response = await service.save_many(batch_entries(), storage)

    assert [result.status for result in response.results] == ["success", "success", "success"]
    assert [result.entry.description for result in response.results] == ["ကားခ", "ထမင်းစား", "ဆေးလိပ်"]
    assert all(result.entry.id for result in response.results)
    assert [result.storage_url for result in response.results] == [
        f"https://sheet/{result.entry.id}" for result in response.results
    ]
    assert [saved.amount for saved in storage.saved] == [200, 10000, 1000]
    assert hook.calls == 1  # one cache invalidation for the whole batch


async def test_batch_write_failure_writes_nothing():
    hook = CountingHook()
    service, _, _ = entry_service(FakeExtractor(None), on_saved=hook)

    with pytest.raises(StorageWriteError):
        await service.save_many(batch_entries(), AllFailStorage())
    assert hook.calls == 0


async def test_short_result_list_is_a_write_error():
    service, _, _ = entry_service(FakeExtractor(None))

    with pytest.raises(StorageWriteError, match="3 entries"):
        await service.save_many(batch_entries(), ShortStorage())


async def test_partial_batch_reports_per_item_and_still_notifies():
    hook = CountingHook()
    service, _, _ = entry_service(FakeExtractor(None), on_saved=hook)

    response = await service.save_many(batch_entries(), MixedStorage())

    assert [result.status for result in response.results] == ["success", "failed", "success"]
    assert response.results[1].error == "notion said no"
    assert hook.calls == 1  # something landed, so insights must refresh


# --- batch: slips --------------------------------------------------------------------

def slip_entry(slip_hash, amount=120, **overrides):
    fields = dict(type="expense", amount=amount, currency="THB", date=date(2026, 11, 12),
                  category="Food", description="Lunch", payment_channel="Cash",
                  source="slip", slip_hash=slip_hash)
    return EntryCreate(**{**fields, **overrides})


async def test_batch_claims_every_slip_hash_before_writing():
    dedup = FakeDedup()
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup)
    storage = LinkStorage()

    response = await service.save_many([slip_entry("h1"), slip_entry("h2")], storage)

    assert [result.status for result in response.results] == ["success", "success"]
    assert dedup.hashes == {"h1", "h2"}  # kept, so the photos stay deduplicated
    assert len(storage.saved) == 2


async def test_batch_reports_an_already_saved_slip_as_its_own_failed_item():
    # Saved from another tab between extract and save: only that item fails.
    dedup = FakeDedup({"h2"})
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup)
    storage = LinkStorage()

    response = await service.save_many(
        [slip_entry("h1"), slip_entry("h2"), slip_entry("h3")], storage
    )

    assert [result.status for result in response.results] == ["success", "failed", "success"]
    assert response.results[1].error == "duplicate_entry"
    # Results stay in request order, and the duplicate never reached storage.
    assert [saved.amount for saved in storage.saved] == [120, 120]
    assert dedup.hashes == {"h1", "h2", "h3"}  # h1/h3 claimed; h2 was already there


async def test_batch_write_failure_releases_every_claim_it_took():
    dedup = FakeDedup()
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup)

    with pytest.raises(StorageWriteError):
        await service.save_many([slip_entry("h1"), slip_entry("h2")], AllFailStorage())

    assert dedup.hashes == set()  # nothing landed, so both can be saved again


async def test_a_claim_error_writes_nothing_and_holds_no_claims():
    # The batch is claimed in one statement, so a DB error claims nothing at all.
    class ExplodingClaimDedup(FakeDedup):
        async def claim_many(self, file_hashes: list[str]) -> set[str]:
            raise RuntimeError("dedup claim failed")  # a DB error, not a duplicate

    dedup = ExplodingClaimDedup()
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup)
    storage = CountingStorage()

    with pytest.raises(RuntimeError, match="dedup claim failed"):
        await service.save_many([slip_entry("h1"), slip_entry("h2")], storage)

    assert dedup.hashes == set()  # no claim survives the failure
    assert storage.insert_calls == 0  # and nothing was written


async def test_batch_partial_failure_releases_only_the_failed_items_claim():
    dedup = FakeDedup()
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup)

    response = await service.save_many(
        [slip_entry("h1"), slip_entry("h2"), slip_entry("h3")], MixedStorage()
    )

    assert [result.status for result in response.results] == ["success", "failed", "success"]
    # The failed slip didn't land, so its claim goes back and a retry can save it.
    assert dedup.hashes == {"h1", "h3"}


async def test_batch_of_only_already_saved_slips_never_touches_storage():
    dedup = FakeDedup({"h1", "h2"})
    hook = CountingHook()
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup, on_saved=hook)
    storage = CountingStorage()

    response = await service.save_many([slip_entry("h1"), slip_entry("h2")], storage)

    assert [result.status for result in response.results] == ["failed", "failed"]
    assert [result.error for result in response.results] == ["duplicate_entry"] * 2
    assert storage.insert_calls == 0
    assert hook.calls == 0


async def test_batch_mixes_slips_with_plain_entries():
    dedup = FakeDedup({"h1"})
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup)
    storage = LinkStorage()
    plain = EntryCreate(
        type="expense", amount=200, currency="MMK", date=date(2026, 11, 12),
        category="Transportation", description="ကားခ", payment_channel="Cash", source="text",
    )

    response = await service.save_many([slip_entry("h1"), plain, slip_entry("h2")], storage)

    assert [result.status for result in response.results] == ["failed", "success", "success"]
    assert response.results[0].error == "duplicate_entry"
    assert [saved.description for saved in storage.saved] == ["ကားခ", "Lunch"]
    assert dedup.hashes == {"h1", "h2"}


# --- router ------------------------------------------------------------------------------

class DownStorage(RecordingStorage):
    async def insert_many(self, items):
        raise StorageWriteError("backend down")


@pytest.fixture
def http():
    extractor = FakeExtractor([
        expense("ကားခ", amount=200),
        expense("ထမင်းစား", amount=10000, category="Food"),
        expense("ဆေးလိပ်", amount=1000),
    ])
    service, _, _ = entry_service(extractor)
    storage = LinkStorage()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=1, default_currency="MMK", default_payment_channel="Cash"
    )
    app.dependency_overrides[get_entry_service] = lambda: service
    app.dependency_overrides[get_storage_service] = lambda: storage
    app.dependency_overrides[get_storage_tag] = lambda: ("google_sheets", "sheet-1")
    yield TestClient(app), storage
    app.dependency_overrides.clear()


def test_extract_over_http_returns_a_drafts_array(http):
    client, storage = http

    response = client.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": TEXT})

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "draft"
    assert "draft" not in body  # the single-draft field is gone
    assert [draft["amount"] for draft in body["drafts"]] == [200, 10000, 1000]
    assert storage.saved == []


def test_batch_over_http_saves_the_reviewed_drafts(http):
    client, storage = http
    entries = [entry.model_dump(mode="json") for entry in batch_entries()]

    response = client.post("/api/v1/entries/batch", json={"entries": entries})

    assert response.status_code == 201
    body = response.json()
    assert [result["status"] for result in body["results"]] == ["success"] * 3
    assert [result["entry"]["amount"] for result in body["results"]] == [200, 10000, 1000]
    assert len(storage.saved) == 3


def test_batch_over_http_rejects_an_empty_list(http):
    client, _ = http
    response = client.post("/api/v1/entries/batch", json={"entries": []})
    assert response.status_code == 422


def test_batch_over_http_accepts_slip_hashes(http):
    client, storage = http
    entry = batch_entries()[0].model_dump(mode="json")
    entry["slip_hash"] = "abc"
    response = client.post("/api/v1/entries/batch", json={"entries": [entry]})
    assert response.status_code == 201
    assert response.json()["results"][0]["status"] == "success"
    assert len(storage.saved) == 1


def test_batch_over_http_rejects_the_same_slip_hash_twice(http):
    client, _ = http
    entry = batch_entries()[0].model_dump(mode="json")
    entry["slip_hash"] = "abc"
    response = client.post("/api/v1/entries/batch", json={"entries": [entry, {**entry, "amount": 99}]})
    assert response.status_code == 422


def test_batch_over_http_maps_a_storage_failure_to_502(http):
    client, _ = http
    app.dependency_overrides[get_storage_service] = lambda: DownStorage()
    entries = [entry.model_dump(mode="json") for entry in batch_entries()]

    response = client.post("/api/v1/entries/batch", json={"entries": entries})

    assert response.status_code == 502
    assert response.json()["code"] == "storage_write_failed"


# --- batch: the real DuplicateChecker (H6) --------------------------------------------
# FakeDedup can't expire ORM objects; these run the production wiring on SQLite with a
# real User row, so a duplicate claim exercises what Postgres does in production.

from models.users import User  # noqa: E402
from services.dedup.hash_checker import DuplicateChecker  # noqa: E402
from services.entries.entry_defaults import EntryDefaults  # noqa: E402
from services.storage import record_cache  # noqa: E402


async def signed_in_user(db) -> User:
    user = User(google_sub="g-h6", default_storage_provider="google_sheets")
    db.add(user)
    await db.commit()
    return user


def wired_entry_service(db, user):
    """Built exactly as the request dependencies build it."""
    extractor = FakeExtractor(None)
    return get_entry_service(
        image_extraction=extractor,
        text_extraction=extractor,
        audio_extraction=extractor,
        dedup=DuplicateChecker(db, user.id),
        defaults=EntryDefaults(user),
        current_user=user,
    )


def seed_cache(user_id):
    record_cache._records[user_id] = record_cache._Entry(tag=("google_sheets", "s"), fetched_at=None, records=[])


async def stored_hashes(db, user_id):
    return await DuplicateChecker(db, user_id).exists_many(["h1", "h2", "h3"])


async def test_real_dedup_batch_with_an_already_saved_slip_saves_the_rest(db):
    user = await signed_in_user(db)
    user_id = user.id
    await DuplicateChecker(db, user_id).claim("h2")  # saved earlier from another tab
    seed_cache(user_id)
    storage = LinkStorage()

    response = await wired_entry_service(db, user).save_many(
        [slip_entry("h1"), slip_entry("h2"), slip_entry("h3")], storage
    )

    assert [result.status for result in response.results] == ["success", "failed", "success"]
    assert response.results[1].error == "duplicate_entry"
    assert len(storage.saved) == 2
    assert user_id not in record_cache._records  # on_saved ran, so the cache was cleared
    assert await stored_hashes(db, user_id) == {"h1", "h2", "h3"}


async def test_real_dedup_write_failure_releases_only_this_requests_claims(db):
    user = await signed_in_user(db)
    user_id = user.id
    await DuplicateChecker(db, user_id).claim("h2")

    with pytest.raises(StorageWriteError):
        await wired_entry_service(db, user).save_many(
            [slip_entry("h1"), slip_entry("h2"), slip_entry("h3")], AllFailStorage()
        )

    assert await stored_hashes(db, user_id) == {"h2"}  # h1/h3 given back, the earlier h2 kept


# --- claims after a write that may have landed (503 storage_write_uncertain) ---------------

from sqlalchemy import select  # noqa: E402

from models.storage import ExpensesDedup  # noqa: E402
from services.entries.entry_service import DuplicateEntryError  # noqa: E402
from services.storage.errors import StorageRateLimitedError, StorageWriteUncertainError  # noqa: E402


class UncertainOnceStorage(LinkStorage):
    """The first write gets no clear answer; `landed` says whether it was applied anyway."""

    def __init__(self, landed: bool):
        super().__init__()
        self.landed = landed
        self.failed_once = False
        self.writes = 0

    async def insert_many(self, items):
        self.writes += 1
        if not self.failed_once:
            self.failed_once = True
            if self.landed:
                await super().insert_many(items)
            raise StorageWriteUncertainError("ReadTimeout")
        return await super().insert_many(items)


async def claim_rows(db, user_id):
    rows = (await db.execute(
        select(ExpensesDedup.hash, ExpensesDedup.pending, ExpensesDedup.record_id)
        .where(ExpensesDedup.user_id == user_id)
        .execution_options(populate_existing=True)
    )).all()
    return {file_hash: (pending, record_id) for file_hash, pending, record_id in rows}


async def test_uncertain_batch_keeps_the_claims_pending_with_the_sent_ids(db):
    user = await signed_in_user(db)
    user_id = user.id
    storage = UncertainOnceStorage(landed=True)

    with pytest.raises(StorageWriteUncertainError):
        await wired_entry_service(db, user).save_many([slip_entry("h1"), slip_entry("h2")], storage)

    rows = await claim_rows(db, user_id)
    assert {h: pending for h, (pending, _) in rows.items()} == {"h1": True, "h2": True}
    assert {record_id for _, record_id in rows.values()} == {record.id for record in storage.saved}


async def test_retry_after_an_uncertain_write_that_landed_is_a_duplicate(db):
    user = await signed_in_user(db)
    user_id = user.id
    storage = UncertainOnceStorage(landed=True)
    service = wired_entry_service(db, user)
    with pytest.raises(StorageWriteUncertainError):
        await service.save_many([slip_entry("h1"), slip_entry("h2")], storage)

    response = await wired_entry_service(db, user).save_many([slip_entry("h1"), slip_entry("h2")], storage)

    assert [result.error for result in response.results] == ["duplicate_entry", "duplicate_entry"]
    assert len(storage.saved) == 2  # not written twice
    assert await claim_rows(db, user_id) == {"h1": (False, None), "h2": (False, None)}


async def test_retry_after_an_uncertain_write_that_did_not_land_saves_it(db):
    user = await signed_in_user(db)
    user_id = user.id
    storage = UncertainOnceStorage(landed=False)
    with pytest.raises(StorageWriteUncertainError):
        await wired_entry_service(db, user).save_many([slip_entry("h1")], storage)

    response = await wired_entry_service(db, user).save_many([slip_entry("h1")], storage)

    assert [result.status for result in response.results] == ["success"]
    assert len(storage.saved) == 1
    assert await claim_rows(db, user_id) == {"h1": (False, None)}  # claimed for good now


async def test_single_save_retry_after_an_uncertain_write(db):
    user = await signed_in_user(db)
    landed = UncertainOnceStorage(landed=True)
    with pytest.raises(StorageWriteUncertainError):
        await wired_entry_service(db, user).save(slip_entry("h1"), landed)
    with pytest.raises(DuplicateEntryError):
        await wired_entry_service(db, user).save(slip_entry("h1"), landed)
    assert len(landed.saved) == 1

    lost = UncertainOnceStorage(landed=False)
    with pytest.raises(StorageWriteUncertainError):
        await wired_entry_service(db, user).save(slip_entry("h2"), lost)
    saved = await wired_entry_service(db, user).save(slip_entry("h2"), lost)
    assert saved.entry.id == lost.saved[0].id


async def test_a_rate_limited_write_still_releases_the_claims(db):
    user = await signed_in_user(db)
    user_id = user.id

    class RateLimited(LinkStorage):
        async def insert_many(self, items):
            raise StorageRateLimitedError(2.0)  # refused: nothing written

    with pytest.raises(StorageRateLimitedError):
        await wired_entry_service(db, user).save_many([slip_entry("h1")], RateLimited())
    assert await claim_rows(db, user_id) == {}


async def test_only_one_request_takes_over_a_pending_claim(db):
    user = await signed_in_user(db)
    checker = DuplicateChecker(db, user.id)
    await checker.claim("h1")
    await checker.mark_pending({"h1": "rec-1"})

    assert await checker.take_over("h1", "rec-1") is True
    assert await checker.take_over("h1", "rec-1") is False  # the other request lost the race


async def test_pending_claims_are_not_reported_as_already_saved(db):
    user = await signed_in_user(db)
    checker = DuplicateChecker(db, user.id)
    await checker.claim_many(["h1", "h2"])
    await checker.mark_pending({"h1": "rec-1"})

    # Extract and import preview run normally for h1; save/commit checks storage.
    assert await checker.exists("h1") is False
    assert await checker.exists_many(["h1", "h2"]) == {"h2"}


# --- client_id: retry-safe saves without a slip (M4) ----------------------------------------

from services.dedup.pending import resolve_pending  # noqa: E402
from services.storage.errors import WRITE_UNCERTAIN, RecordNotFoundError  # noqa: E402


def manual_entry(client_id=None, amount=120, **overrides):
    return slip_entry(None, amount=amount, source="manual", client_id=client_id, **overrides)


async def test_a_retried_save_that_landed_is_replayed_not_written_twice(db):
    user = await signed_in_user(db)
    storage = LinkStorage()
    client_id = uuid.uuid4()

    first = await wired_entry_service(db, user).save(manual_entry(client_id), storage)
    again = await wired_entry_service(db, user).save(manual_entry(client_id), storage)

    assert len(storage.saved) == 1
    assert (first.replayed, again.replayed) == (False, True)
    assert again.entry.id == first.entry.id == str(client_id)  # written with the client's id
    assert again.storage_url == first.storage_url


async def test_a_retried_batch_replays_what_landed_and_writes_the_rest(db):
    user = await signed_in_user(db)
    storage = LinkStorage()
    saved_id, new_id = uuid.uuid4(), uuid.uuid4()
    await wired_entry_service(db, user).save_many([manual_entry(saved_id)], storage)

    response = await wired_entry_service(db, user).save_many(
        [manual_entry(saved_id), manual_entry(new_id, amount=50)], storage
    )

    assert [(r.status, r.replayed) for r in response.results] == [("success", True), ("success", False)]
    assert [record.id for record in storage.saved] == [str(saved_id), str(new_id)]


async def test_a_replay_alone_writes_nothing_but_refreshes_the_cache(db):
    user = await signed_in_user(db)
    storage = LinkStorage()
    client_id = uuid.uuid4()
    await wired_entry_service(db, user).save(manual_entry(client_id), storage)
    seed_cache(user.id)
    writes = len(storage.saved)

    response = await wired_entry_service(db, user).save_many([manual_entry(client_id)], storage)

    assert response.results[0].replayed and len(storage.saved) == writes
    assert user.id not in record_cache._records


async def test_retry_after_an_uncertain_save_that_landed_is_replayed(db):
    user = await signed_in_user(db)
    storage = UncertainOnceStorage(landed=True)
    client_id = uuid.uuid4()
    with pytest.raises(StorageWriteUncertainError):
        await wired_entry_service(db, user).save(manual_entry(client_id), storage)
    assert await claim_rows(db, user.id) == {f"entry:{client_id}": (True, str(client_id))}

    response = await wired_entry_service(db, user).save(manual_entry(client_id), storage)

    assert response.replayed and len(storage.saved) == 1
    assert await claim_rows(db, user.id) == {f"entry:{client_id}": (False, None)}


async def test_retry_after_an_uncertain_save_that_did_not_land_writes_it_once(db):
    user = await signed_in_user(db)
    storage = UncertainOnceStorage(landed=False)
    client_id = uuid.uuid4()
    with pytest.raises(StorageWriteUncertainError):
        await wired_entry_service(db, user).save(manual_entry(client_id), storage)

    response = await wired_entry_service(db, user).save(manual_entry(client_id), storage)

    assert not response.replayed and len(storage.saved) == 1
    assert storage.saved[0].id == str(client_id)


async def test_a_failed_save_gives_the_client_id_back(db):
    user = await signed_in_user(db)
    client_id = uuid.uuid4()
    with pytest.raises(StorageWriteError):
        await wired_entry_service(db, user).save_many([manual_entry(client_id)], AllFailStorage())
    assert await claim_rows(db, user.id) == {}

    storage = LinkStorage()
    response = await wired_entry_service(db, user).save(manual_entry(client_id), storage)
    assert not response.replayed and len(storage.saved) == 1


async def test_a_partly_uncertain_batch_keeps_only_that_items_claim_pending(db):
    user = await signed_in_user(db)
    lost, landed = uuid.uuid4(), uuid.uuid4()

    class FirstUncertain(LinkStorage):
        async def insert_many(self, items):
            rest = await super().insert_many(items[1:])
            return [BatchResult(filename="", status="failed", data=items[0], error=WRITE_UNCERTAIN)] + rest

    response = await wired_entry_service(db, user).save_many(
        [manual_entry(lost), manual_entry(landed, amount=50)], FirstUncertain()
    )

    assert [(r.status, r.error) for r in response.results] == [("failed", WRITE_UNCERTAIN), ("success", None)]
    assert await claim_rows(db, user.id) == {
        f"entry:{lost}": (True, str(lost)),
        f"entry:{landed}": (False, None),
    }


async def test_a_duplicate_slip_gives_its_client_id_claim_back(db):
    user = await signed_in_user(db)
    await DuplicateChecker(db, user.id).claim("h1")  # saved earlier from another tab
    client_id = uuid.uuid4()

    with pytest.raises(DuplicateEntryError):
        await wired_entry_service(db, user).save(slip_entry("h1", client_id=client_id), LinkStorage())

    assert await claim_rows(db, user.id) == {"h1": (False, None)}


async def test_saves_without_a_client_id_claim_nothing():
    dedup = FakeDedup()
    service, _, _ = entry_service(FakeExtractor(None), dedup=dedup)
    storage = LinkStorage()

    await service.save(manual_entry(), storage)
    await service.save(manual_entry(), storage)

    assert len(storage.saved) == 2 and dedup.hashes == set()  # not retry-safe, as before


def test_the_same_client_id_twice_in_one_batch_is_refused():
    client_id = uuid.uuid4()
    with pytest.raises(ValidationError, match="client_id"):
        EntryBatchCreate(entries=[manual_entry(client_id), manual_entry(client_id, amount=50)])


async def test_a_pending_claim_is_settled_by_entry_id_not_by_record_id(db):
    # Notion addresses pages by page id; the id the write was sent with lives in "Sati ID".
    user = await signed_in_user(db)
    checker = DuplicateChecker(db, user.id)
    await checker.claim("h1")
    await checker.mark_pending({"h1": "sent-id"})

    class NotionLike(LinkStorage):
        async def get_one(self, record_id):
            raise RecordNotFoundError(record_id)  # "sent-id" is no page id

        async def find_by_entry_id(self, entry_id):
            return slip_entry("h1") if entry_id == "sent-id" else None

    assert await resolve_pending(checker, NotionLike(), ["h1"]) == set()  # landed: stays a duplicate
    assert await claim_rows(db, user.id) == {"h1": (False, None)}


def test_client_id_over_http_replays_a_retried_save(http):
    client, storage = http
    body = {"type": "expense", "amount": 80, "currency": "MMK", "date": "2026-11-12", "category": "Food",
            "description": "Tea", "payment_channel": "Cash", "source": "manual",
            "client_id": "9b2f6c1e-2d4a-4f0e-9c1a-3b5e7d9f1a2c"}

    first = client.post("/api/v1/entries", json=body)
    retry = client.post("/api/v1/entries", json=body)

    assert (first.status_code, retry.status_code) == (201, 201)
    assert (first.json()["replayed"], retry.json()["replayed"]) == (False, True)
    assert retry.json()["entry"]["id"] == body["client_id"]
    assert len(storage.saved) == 1

    batch = client.post("/api/v1/entries/batch", json={"entries": [body]})
    assert batch.status_code == 201
    assert batch.json()["results"][0] | {"storage_url": None} == {
        "status": "success", "entry": retry.json()["entry"], "storage_url": None, "error": None, "replayed": True,
    }
    assert len(storage.saved) == 1

    assert client.post("/api/v1/entries", json={**body, "client_id": "not-a-uuid"}).status_code == 422
