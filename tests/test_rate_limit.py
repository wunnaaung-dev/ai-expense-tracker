"""Per-user request limits, the daily Gemini cap and the refresh throttle (M9)."""
import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from core.clock import BANGKOK
from core.dependencies import (
    get_entry_service,
    get_import_service,
    get_storage_service,
    get_text_extraction_service,
)
from core.rate_limit import LIMITS, SlidingWindowLimiter, TooManyRequestsError
from core.security import get_current_user
from main import app
from models.ai_usage import AiUsage
from models.users import User
from schemas.expense import EntryFilter, ExpenseData
from services.auth.auth_service import AuthService
from services.extraction import ai_budget as ai_budget_module
from services.extraction.ai_budget import AiBudget
from services.extraction.errors import AiQuotaExceededError
from services.extraction.gemini_extractor import GeminiExtractor
from services.storage import record_cache
from tests.test_entries import FakeExtractor, entry_service, expense
from tests.test_expense_schema import RecordingStorage
from tests.test_import import VALID_CSV, FakeMapping, import_service, preview


# --- the sliding window ----------------------------------------------------------------


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


def test_a_full_window_refuses_with_the_seconds_until_a_slot_frees():
    clock = Clock()
    limiter = SlidingWindowLimiter({"b": [(2, 60)]}, clock)
    limiter.hit("b", 1)
    clock.now += 10
    limiter.hit("b", 1)
    clock.now += 5
    with pytest.raises(TooManyRequestsError) as excinfo:
        limiter.hit("b", 1)
    assert excinfo.value.retry_after == 45  # the first call ages out at +60
    limiter.hit("b", 2)  # another user has their own window

    clock.now += 45
    limiter.hit("b", 1)  # the refused call was not counted, so waiting is enough


def test_the_hourly_window_holds_after_the_minute_one_clears():
    clock = Clock()
    limiter = SlidingWindowLimiter({"b": [(10, 60), (60, 3600)]}, clock)
    for _ in range(60):
        limiter.hit("b", 1)
        clock.now += 30  # 2 a minute: never the per-minute limit
    with pytest.raises(TooManyRequestsError) as excinfo:
        limiter.hit("b", 1)
    assert excinfo.value.retry_after == 1800  # the first call (at +0) ages out at +3600; now is +1800


def test_the_configured_limits():
    assert LIMITS == {
        "extract": [(10, 60), (60, 3600)],
        "import_preview": [(5, 60), (30, 3600)],
        "export": [(6, 60)],
        "demo_start": [(10, 3600)],
    }


# --- over HTTP -------------------------------------------------------------------------


@pytest.fixture
def as_user():
    """Sign requests in as a given user id; set `as_user.id` to switch."""
    holder = SimpleNamespace(id=1)
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(
        id=holder.id, default_currency="THB"
    )
    yield holder
    app.dependency_overrides.clear()


def extract(http):
    return http.post("/api/v1/entries/extract", data={"type": "expense", "mode": "text", "text": "lunch 120"})


def test_the_11th_extract_in_a_minute_is_429_and_other_users_are_unaffected(as_user):
    service, _, _ = entry_service(FakeExtractor(expense()))
    app.dependency_overrides[get_entry_service] = lambda: service
    http = TestClient(app)

    assert all(extract(http).status_code == 200 for _ in range(10))
    response = extract(http)
    assert response.status_code == 429
    body = response.json()
    assert body["code"] == "too_many_requests"
    assert 1 <= body["retry_after"] <= 60
    assert response.headers["retry-after"] == str(body["retry_after"])

    as_user.id = 2
    assert extract(http).status_code == 200


def test_the_6th_import_preview_in_a_minute_is_429(as_user):
    service = import_service()
    app.dependency_overrides[get_import_service] = lambda: service
    app.dependency_overrides[get_storage_service] = RecordingStorage
    http = TestClient(app)

    assert all(preview(http, VALID_CSV).status_code == 200 for _ in range(5))
    assert preview(http, VALID_CSV).json()["code"] == "too_many_requests"


def test_export_and_its_count_share_one_bucket(as_user):
    app.dependency_overrides[get_storage_service] = RecordingStorage
    http = TestClient(app)

    for path in ["/api/v1/export", "/api/v1/export/count"] * 3:
        assert http.get(path).status_code == 200
    response = http.get("/api/v1/export/count")
    assert response.status_code == 429
    assert response.json()["code"] == "too_many_requests"


# --- the daily Gemini cap --------------------------------------------------------------


async def make_user(db) -> int:
    user = User(google_sub="g-ai", default_storage_provider="google_sheets")
    db.add(user)
    await db.commit()
    return user.id


async def calls_today(db, user_id):
    return (await db.execute(select(AiUsage.calls).where(AiUsage.user_id == user_id))).scalar_one()


async def test_the_call_past_the_daily_cap_is_refused_until_the_next_bangkok_day(db, monkeypatch):
    user_id = await make_user(db)
    monkeypatch.setattr(ai_budget_module, "today", lambda: date(2026, 12, 1))
    budget = AiBudget(db, user_id, limit=3)
    for _ in range(3):
        await budget.consume()

    with pytest.raises(AiQuotaExceededError) as excinfo:
        await budget.consume()
    assert excinfo.value.limit == 3
    assert excinfo.value.resets_at == datetime(2026, 12, 2, tzinfo=BANGKOK)

    monkeypatch.setattr(ai_budget_module, "today", lambda: date(2026, 12, 2))
    await budget.consume()  # a new day, a new row
    assert (await db.execute(select(func.count()).select_from(AiUsage))).scalar_one() == 2


async def test_concurrent_slip_photos_never_pass_the_cap(db, monkeypatch):
    user_id = await make_user(db)
    extractor = GeminiExtractor.__new__(GeminiExtractor)
    extractor.budget = AiBudget(db, user_id, limit=150)
    await db.execute(AiUsage.__table__.insert().values(
        user_id=user_id, day=ai_budget_module.today(), calls=147,
    ))
    await db.commit()
    gemini_calls = []

    def fake_generate(contents, schema):
        gemini_calls.append(1)
        return SimpleNamespace(text='{"is_valid_receipt": false}')

    monkeypatch.setattr(extractor, "_generate", fake_generate)

    outcomes = await asyncio.gather(
        *(extractor.extract(b"img", "image/png", "expense") for _ in range(10)),
        return_exceptions=True,
    )
    assert len(gemini_calls) == 3  # calls 148-150; the 151st and later never reach Gemini
    assert sum(isinstance(item, AiQuotaExceededError) for item in outcomes) == 7


def test_ai_quota_exceeded_is_429_with_its_limit_and_reset_time(as_user):
    class QuotaExtractor(FakeExtractor):
        async def extract_from_text(self, text, entry_type):
            raise AiQuotaExceededError(150, datetime(2026, 12, 2, tzinfo=BANGKOK))

    service, _, _ = entry_service(QuotaExtractor(expense()))
    app.dependency_overrides[get_entry_service] = lambda: service
    response = extract(TestClient(app))
    assert response.status_code == 429
    assert response.json() == {
        "code": "ai_quota_exceeded", "limit": 150, "resets_at": "2026-12-02T00:00:00+07:00",
    }


def test_an_import_preview_past_the_cap_is_429_not_a_degraded_preview(as_user):
    class QuotaMapping(FakeMapping):
        async def classify_categories(self, values, entry_type):
            raise AiQuotaExceededError(150, datetime(2026, 12, 2, tzinfo=BANGKOK))

    service = import_service(mapping=QuotaMapping())
    app.dependency_overrides[get_import_service] = lambda: service
    app.dependency_overrides[get_storage_service] = RecordingStorage
    content = b"Date,Amount,Category\n05/11/2025,100,Snacks\n"
    response = preview(TestClient(app), content)
    assert response.status_code == 429
    assert response.json()["code"] == "ai_quota_exceeded"


async def test_every_extraction_factory_gets_the_one_budgeted_extractor(db, monkeypatch):
    from core import dependencies
    from services.extraction import gemini_extractor

    monkeypatch.setattr(gemini_extractor, "_shared_client", lambda: None)
    user_id = await make_user(db)
    extractor = dependencies.get_gemini_extractor(db, SimpleNamespace(id=user_id))
    assert isinstance(extractor.budget, AiBudget)
    assert extractor.budget.user_id == user_id
    for factory in (
        dependencies.get_image_extraction_service,
        dependencies.get_text_extraction_service,
        dependencies.get_audio_extraction_service,
        dependencies.get_column_mapping_service,
    ):
        assert factory(extractor) is extractor


async def test_delete_account_removes_the_ai_usage_rows(db):
    user_id = await make_user(db)
    await AiBudget(db, user_id, limit=5).consume()
    user = await db.get(User, user_id)
    await AuthService(db).delete_account(user)
    assert (await db.execute(select(func.count()).select_from(AiUsage))).scalar_one() == 0


# --- refresh=true throttle -------------------------------------------------------------


class CountingStorage:
    def __init__(self):
        self.reads = 0

    async def get_all(self, filters: EntryFilter):
        self.reads += 1
        return [ExpenseData(date=date(2026, 11, 1), amount=1, description="x", category="Food")]


TAG = ("google_sheets", "sheet-1")


def age_records(user_id, seconds):
    entry = record_cache._records[user_id]
    record_cache._records[user_id] = entry._replace(
        fetched_at=datetime.now(timezone.utc) - timedelta(seconds=seconds)
    )


async def test_a_refresh_within_10_seconds_is_served_from_the_cache():
    storage = CountingStorage()
    await record_cache.get_records(storage, 1, TAG)
    await record_cache.get_records(storage, 1, TAG, refresh=True)
    assert storage.reads == 1

    age_records(1, 11)
    await record_cache.get_records(storage, 1, TAG, refresh=True)
    assert storage.reads == 2


async def test_more_than_6_real_refreshes_a_minute_are_served_from_the_cache():
    storage = CountingStorage()
    await record_cache.get_records(storage, 1, TAG)
    for _ in range(8):
        age_records(1, 11)
        records, _ = await record_cache.get_records(storage, 1, TAG, refresh=True)
        assert len(records) == 1  # never an error, only cached data
    assert storage.reads == 1 + 6


async def test_a_refresh_with_nothing_cached_always_reads():
    storage = CountingStorage()
    await record_cache.get_records(storage, 1, TAG, refresh=True)
    assert storage.reads == 1
