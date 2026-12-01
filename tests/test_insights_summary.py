"""GET /api/v1/insights/summary: the reducer, both adapters, and the route."""
from datetime import date, datetime, timezone
from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient
from notion_client import APIResponseError
from notion_client.errors import APIErrorCode

from core import clock
from core.dependencies import get_insights_service
from core.security import get_current_user
from main import app
from schemas.expense import ExpenseData
from services.google.errors import GoogleApiError, GooglePermissionError
from services.storage.errors import StoragePermissionError
from services.google_sheets import google_sheets_storage
from services.google_sheets import retry as sheets_retry
from services.google_sheets.google_sheets_storage import GoogleSheetsStorage
from services.google_sheets.schema import build_setup_requests, build_spreadsheet_body
from services.insights.insights_service import InsightsService
from services.insights.summary import (
    CurrencyTotals,
    SummaryRow,
    SummaryTotals,
    build_summary,
    format_units,
    pick_default_currency,
    reduce_summary,
)
from services.notion import notion_storage_service
from services.notion.notion_storage_service import NotionStorageService
from tests.notion_fixtures import FIELD_IDS, ds_properties, with_ids
from services.storage import record_cache
from services.storage.errors import StorageRateLimitedError
from services.storage.filters import matches
from tests.fake_google import FakeGoogle
from tests.test_expense_schema import RecordingStorage

TODAY = date(2026, 11, 19)
NOW = datetime(2026, 11, 19, 3, 0, tzinfo=timezone.utc)
RANGE_FROM, RANGE_TO = date(2026, 11, 1), date(2026, 11, 30)


def row(day=None, entry_type="expense", amount=10, currency="THB", row_id="r-1"):
    return SummaryRow(id=row_id, date=day, entry_type=entry_type, amount=amount, currency=currency)


def totals_for(rows, start=RANGE_FROM, end=RANGE_TO):
    return reduce_summary(rows, start, end)


# --- reducer -------------------------------------------------------------------------

def test_totals_are_per_currency_with_counts():
    totals = totals_for([
        row(date(2026, 11, 2), amount=100, currency="THB"),
        row(date(2026, 11, 3), amount=40, currency="THB", entry_type="income"),
        row(date(2026, 11, 4), amount=5000, currency="MMK"),
        row(date(2026, 11, 5), amount=7, currency="USD", entry_type="income"),
    ])
    assert set(totals.currencies) == {"THB", "MMK", "USD"}
    thb = totals.currencies["THB"]
    assert (thb.expense_units, thb.income_units) == (10000, 4000)  # integer minor units
    assert (thb.expense_count, thb.income_count) == (1, 1)
    assert totals.currencies["MMK"].expense_units == 5000  # MMK has no minor units
    assert totals.currencies["USD"].income_units == 700
    assert totals.skipped == 0


def test_range_is_inclusive_and_out_of_range_rows_are_not_skipped():
    totals = totals_for([
        row(date(2026, 11, 1), amount=1),
        row(date(2026, 11, 30), amount=2),
        row(date(2026, 10, 31), amount=3),
        row(date(2026, 12, 1), amount=4),
    ])
    assert totals.currencies["THB"].expense_units == 300  # both ends count; the rest are outside
    assert totals.skipped == 0  # out-of-range rows are simply not counted


def test_iso_datetimes_are_converted_to_bangkok_before_comparing():
    # 17:00 UTC on Nov 1 is already Nov 2 in Bangkok (+07): outside a range ending Nov 1.
    outside = totals_for([row("2026-11-01T17:00:00Z", amount=10)],
                         start=date(2026, 11, 1), end=date(2026, 11, 1))
    assert outside.currencies == {} and outside.skipped == 0

    inside = totals_for([row("2026-11-01T16:59:00Z", amount=10)],
                        start=date(2026, 11, 1), end=date(2026, 11, 1))
    assert inside.currencies["THB"].expense_units == 1000


def test_sheets_serials_and_iso_dates_land_on_the_right_day():
    serial = (date(2026, 11, 5) - date(1899, 12, 30)).days
    totals = totals_for([row(serial, amount=1), row("2026-11-06", amount=2)])
    assert totals.currencies["THB"].expense_units == 300


def test_blank_type_is_expense_and_matching_is_case_insensitive():
    totals = totals_for([
        row(date(2026, 11, 2), amount=1, entry_type=None),
        row(date(2026, 11, 2), amount=2, entry_type="INCOME"),
        row(date(2026, 11, 2), amount=3, entry_type=" Expense "),
    ])
    thb = totals.currencies["THB"]
    assert (thb.expense_count, thb.income_count) == (2, 1)
    assert (thb.expense_units, thb.income_units) == (400, 200)


def test_negative_expense_is_read_as_its_absolute_value():
    totals = totals_for([
        row(date(2026, 11, 2), amount=-250.5),
        row(date(2026, 11, 2), amount=-10, entry_type="income"),
    ])
    thb = totals.currencies["THB"]
    assert thb.expense_units == 25050 and thb.income_units == -1000


def test_blank_currency_counts_as_thb():
    totals = totals_for([row(date(2026, 11, 2), amount=10, currency=None)])
    assert totals.currencies["THB"].expense_units == 1000


def test_amounts_are_summed_in_minor_units_without_float_drift():
    totals = totals_for([row(date(2026, 11, 2), amount=0.1), row(date(2026, 11, 3), amount=0.2)])
    assert format_units(totals.currencies["THB"].expense_units, "THB") == "0.30"


def test_half_up_rounding_and_text_amounts():
    cents = totals_for([row(date(2026, 11, 2), amount=10.105)])
    assert format_units(cents.currencies["THB"].expense_units, "THB") == "10.11"  # half away from zero
    with_comma = totals_for([row(date(2026, 11, 2), amount="1,250.5", currency="USD")])
    assert format_units(with_comma.currencies["USD"].expense_units, "USD") == "1250.50"


def test_unreadable_rows_are_skipped_and_counted():
    totals = totals_for([
        row(date(2026, 11, 2), amount="not a number"),
        row(date(2026, 11, 2), amount=None),
        row("long ago", amount=1),
        row(date(2026, 11, 2), amount=1, entry_type="transfer"),
        row(date(2026, 11, 2), amount=1, currency="EUR"),
        row(date(2026, 11, 2), amount=1),  # the readable one still counts
    ])
    assert totals.skipped == 5
    assert totals.currencies["THB"].expense_count == 1


def test_a_fully_blank_row_is_not_a_record_and_not_skipped():
    blank = SummaryRow(id=None, date=None, entry_type=None, amount=None, currency=None)
    only_id = SummaryRow(id="row-9", date=None, entry_type=None, amount=None, currency=None)
    totals = totals_for([blank, only_id])
    assert totals.skipped == 1  # the empty row is nothing; the id-only row is broken
    assert totals.currencies == {}


# --- response building ---------------------------------------------------------------

def build_response(totals, currency=None, user_default="USD", start=RANGE_FROM, end=RANGE_TO):
    return build_summary(totals, start, end, user_default, currency, NOW)


def test_format_units_keeps_currency_precision():
    assert format_units(0, "THB") == "0.00"
    assert format_units(-1010, "THB") == "-10.10"
    assert format_units(5000, "MMK") == "5000"
    assert format_units(700, "USD") == "7.00"


def test_default_currency_prefers_the_users_then_the_busiest():
    totals = {"THB": CurrencyTotals(expense_count=2), "USD": CurrencyTotals(income_count=1)}
    assert pick_default_currency(totals, "USD") == "USD"  # the user's default has records
    assert pick_default_currency(totals, "MMK") == "THB"  # busiest instead
    tied = {"USD": CurrencyTotals(expense_count=5), "THB": CurrencyTotals(expense_count=5)}
    assert pick_default_currency(tied, "MMK") == "THB"  # ties break in CURRENCIES order
    assert pick_default_currency({}, "MMK") == "MMK"  # nothing in the range


def test_build_summary_orders_currencies_and_formats_money():
    totals = SummaryTotals(currencies={
        "USD": CurrencyTotals(income_units=700, income_count=1),
        "THB": CurrencyTotals(expense_units=1050, expense_count=2),
    })
    body = build_response(totals, user_default="MMK")

    assert [c.currency for c in body.currencies] == ["THB", "USD"]  # CURRENCIES order
    thb, usd = body.currencies
    assert (thb.income, thb.expense, thb.net) == ("0.00", "10.50", "-10.50")
    assert (thb.income_count, thb.expense_count) == (0, 2)
    assert (usd.income, usd.expense, usd.net) == ("7.00", "0.00", "7.00")
    assert body.default_currency == "THB"  # the user's MMK has no records → busiest
    assert body.period.date_from == RANGE_FROM and body.period.date_to == RANGE_TO
    assert body.generated_at == NOW and body.skipped == 0


def test_currency_filter_returns_only_that_currency_with_zeros_when_absent():
    totals = SummaryTotals(currencies={"THB": CurrencyTotals(expense_units=100, expense_count=1)})
    only_mmk = build_response(totals, currency="MMK")

    assert [c.currency for c in only_mmk.currencies] == ["MMK"]
    (mmk,) = only_mmk.currencies
    assert (mmk.income, mmk.expense, mmk.net) == ("0", "0", "0")
    assert (mmk.income_count, mmk.expense_count) == (0, 0)
    assert only_mmk.default_currency == "MMK"


def test_response_uses_camel_case_aliases():
    dumped = build_response(SummaryTotals()).model_dump(by_alias=True, mode="json")
    assert set(dumped) == {"period", "currencies", "defaultCurrency", "generatedAt", "skipped"}
    assert set(dumped["period"]) == {"from", "to"}


# --- the storage default (in-memory backends inherit it) ------------------------------

async def test_default_get_summary_reads_the_range_and_reduces_it():
    storage = RecordingStorage()
    await storage.insert_many([
        ExpenseData(date=date(2026, 11, 3), amount=50, description="", currency="THB", type="expense"),
        ExpenseData(date=date(2026, 10, 31), amount=999, description="", currency="THB", type="expense"),
        ExpenseData(date=date(2026, 11, 4), amount=10, description="", currency="USD", type="income"),
    ])

    totals = await storage.get_summary(RANGE_FROM, RANGE_TO)

    assert totals.currencies["THB"].expense_units == 5000  # the October row is outside
    assert totals.currencies["USD"].income_units == 1000
    assert totals.skipped == 0


# --- Google Sheets adapter -------------------------------------------------------------

@pytest.fixture(autouse=True)
def clear_column_cache():
    google_sheets_storage.clear_column_cache()
    yield
    google_sheets_storage.clear_column_cache()


@pytest.fixture
async def fake():
    fake = FakeGoogle()
    created = await fake.create_spreadsheet(build_spreadsheet_body())
    sheet_id = created["sheets"][0]["properties"]["sheetId"]
    await fake.batch_update(created["spreadsheetId"], build_setup_requests(sheet_id))
    return fake


@pytest.fixture
async def storage(fake):
    return GoogleSheetsStorage(fake, fake.only().spreadsheet_id, user_id=1)


@pytest.fixture
def no_sleep(monkeypatch):
    """Skip the real backoff in both adapters; record what would have been slept instead."""
    slept = []

    async def pause(seconds):
        slept.append(seconds)

    monkeypatch.setattr(sheets_retry, "pause", pause)  # the Sheets backoff lives in retry.py now
    monkeypatch.setattr(notion_storage_service, "_pause", pause)
    return slept


async def insert(storage, *items):
    await storage.insert_many(list(items))


def record(day, amount, currency="THB", entry_type="expense"):
    return ExpenseData(date=day, amount=amount, description="", currency=currency, type=entry_type)


async def test_sheets_summary_reads_only_the_five_columns_in_one_call(storage, fake):
    await insert(storage,
                 record(date(2026, 11, 2), 120.5),
                 record(date(2026, 11, 5), 3000, entry_type="income"),
                 record(date(2026, 10, 31), 99))  # outside the range

    totals = await storage.get_summary(RANGE_FROM, RANGE_TO)

    thb = totals.currencies["THB"]
    assert (thb.expense_units, thb.income_units) == (12050, 300000)  # dates came back as serials
    assert (thb.expense_count, thb.income_count) == (1, 1)
    assert totals.skipped == 0
    assert fake.grid_multi_calls == 1  # one batched read for all five columns


async def test_sheets_summary_reads_a_blank_currency_as_thb(storage):
    await insert(storage, ExpenseData(date=date(2026, 11, 2), amount=40, description="",
                                      currency=None, type="expense"))

    totals = await storage.get_summary(RANGE_FROM, RANGE_TO)

    assert totals.currencies["THB"].expense_units == 4000


async def test_sheets_summary_skips_rows_it_cannot_read(storage, fake):
    await insert(storage, record(date(2026, 11, 2), 10))
    fake.main_tab().set_cell(1, fake.header_index("Amount"), "not a number")

    totals = await storage.get_summary(RANGE_FROM, RANGE_TO)

    assert totals.skipped == 1 and totals.currencies == {}


class RateLimitedApi:
    """FakeGoogle whose summary reads fail with 429 `failures` times (None = always)."""

    def __init__(self, api, failures):
        self._api = api
        self.failures = failures
        self.calls = 0

    def __getattr__(self, name):
        return getattr(self._api, name)

    async def get_grid_values_multi(self, spreadsheet_id, grid_ranges):
        self.calls += 1
        if self.failures is None or self.failures > 0:
            if self.failures is not None:
                self.failures -= 1
            raise GoogleApiError(429, "rate limited", headers=httpx.Headers({"Retry-After": "3"}))
        return await self._api.get_grid_values_multi(spreadsheet_id, grid_ranges)


async def test_sheets_summary_retries_a_rate_limit_once(fake, no_sleep):
    api = RateLimitedApi(fake, failures=1)
    storage = GoogleSheetsStorage(api, fake.only().spreadsheet_id, user_id=1)

    totals = await storage.get_summary(RANGE_FROM, RANGE_TO)  # succeeds on the retry

    assert api.calls == 2 and no_sleep == [3.0]
    assert totals.currencies == {}


async def test_sheets_summary_gives_up_with_retry_after(fake, no_sleep):
    api = RateLimitedApi(fake, failures=None)
    storage = GoogleSheetsStorage(api, fake.only().spreadsheet_id, user_id=1)

    with pytest.raises(StorageRateLimitedError) as info:
        await storage.get_summary(RANGE_FROM, RANGE_TO)

    assert api.calls == 2  # the first try plus one retry
    assert info.value.retry_after == 3.0
    assert no_sleep == [3.0]


# --- Notion adapter ----------------------------------------------------------------------

def notion_page(page_id, day="2026-11-05", amount=100, entry_type=None, currency=None):
    properties = {
        "Date": {"date": {"start": day}},
        "Amount": {"number": amount},
    }
    if entry_type is not None:
        properties["Type"] = {"select": {"name": entry_type}}
    if currency is not None:
        properties["Currency"] = {"select": {"name": currency}}
    return {"id": page_id, "properties": with_ids(properties)}


class QueryScript:
    """data_sources.query answering with scripted pages in order and recording the bodies."""

    def __init__(self, *pages):
        self.pages = list(pages)
        self.bodies = []

    async def query(self, data_source_id, **body):
        self.bodies.append(body)
        return self.pages.pop(0)


def notion_service(query):
    service = NotionStorageService(token="t", database_id="db")
    service._data_source_id = "ds"

    async def retrieve(data_source_id):
        return {"properties": ds_properties()}

    service.client = SimpleNamespace(data_sources=SimpleNamespace(query=query.query, retrieve=retrieve))
    return service


async def test_notion_summary_paginates_with_the_date_filter():
    query = QueryScript(
        {"results": [notion_page("p-1", day="2026-11-02", amount=10)],
         "has_more": True, "next_cursor": "c1"},
        {"results": [notion_page("p-2", day="2026-11-03", amount=20,
                                 entry_type="income", currency="USD")],
         "has_more": False, "next_cursor": None},
    )
    service = notion_service(query)

    totals = await service.get_summary(RANGE_FROM, RANGE_TO)

    assert totals.currencies["THB"].expense_units == 1000
    assert totals.currencies["USD"].income_units == 2000
    assert len(query.bodies) == 2
    assert query.bodies[1]["start_cursor"] == "c1"
    conditions = query.bodies[0]["filter"]["and"]
    # Filtered by the Date property's id (survives a rename), sorted by its current name.
    assert {"property": FIELD_IDS["date"], "date": {"on_or_after": "2026-11-01"}} in conditions
    assert {"property": FIELD_IDS["date"], "date": {"on_or_before": "2026-11-30"}} in conditions
    assert query.bodies[0]["sorts"] == [{"property": "Date", "direction": "descending"}]


async def test_notion_summary_reads_raw_properties_and_skips_what_is_unreadable():
    query = QueryScript({"results": [
        notion_page("p-1"),  # no Type → expense, no Currency → THB
        notion_page("p-2", amount=None),  # no amount
        notion_page("p-3", day="not-a-date", amount=5),
        notion_page("p-4", amount=7, entry_type="income"),
    ], "has_more": False, "next_cursor": None})
    service = notion_service(query)

    totals = await service.get_summary(RANGE_FROM, RANGE_TO)

    thb = totals.currencies["THB"]
    assert (thb.expense_units, thb.income_units) == (10000, 700)
    assert totals.skipped == 2  # the amountless and undated pages


class RateLimitedQuery:
    """query that fails with 429 `failures` times (None = always), then answers `page`."""

    def __init__(self, page, failures):
        self.page = page
        self.failures = failures
        self.calls = 0

    async def query(self, data_source_id, **body):
        self.calls += 1
        if self.failures is None or self.failures > 0:
            if self.failures is not None:
                self.failures -= 1
            raise APIResponseError(APIErrorCode.RateLimited, 429, "rate limited",
                                   httpx.Headers({"Retry-After": "2"}), "")
        return self.page


async def test_notion_summary_retries_a_rate_limit_once(no_sleep):
    page = {"results": [notion_page("p-1", amount=10)], "has_more": False, "next_cursor": None}
    query = RateLimitedQuery(page, failures=1)
    service = notion_service(query)

    totals = await service.get_summary(RANGE_FROM, RANGE_TO)

    assert query.calls == 2 and no_sleep == [2.0]
    assert totals.currencies["THB"].expense_units == 1000


async def test_notion_summary_gives_up_with_retry_after(no_sleep):
    query = RateLimitedQuery(None, failures=None)
    service = notion_service(query)

    with pytest.raises(StorageRateLimitedError) as info:
        await service.get_summary(RANGE_FROM, RANGE_TO)

    assert query.calls == 2 and no_sleep == [2.0]
    assert info.value.retry_after == 2.0


async def test_notion_summary_maps_a_revoked_token_to_needs_permission():
    class UnauthorizedQuery:
        async def query(self, data_source_id, **body):
            raise APIResponseError(APIErrorCode.Unauthorized, 401, "token revoked",
                                   httpx.Headers(), "")

    service = notion_service(UnauthorizedQuery())

    with pytest.raises(StoragePermissionError) as info:
        await service.get_summary(RANGE_FROM, RANGE_TO)
    assert info.value.provider == "notion"  # the frontend reconnects Notion, not Google


# --- route -------------------------------------------------------------------------------

def rec(day, amount, entry_type="expense", currency="THB"):
    return ExpenseData(date=day, amount=amount, description="", type=entry_type, currency=currency)


SAMPLE = [
    rec(date(2026, 11, 3), 100),
    rec(date(2026, 11, 4), 40, entry_type="income", currency="USD"),
    rec(date(2026, 11, 5), 5000, currency="MMK"),
    rec(date(2026, 10, 31), 999),  # before the default month
    rec(date(2026, 12, 25), 777, currency="USD"),  # after it
]

USER = SimpleNamespace(id=1, default_currency="USD", week_start="monday")


class CountingStorage(RecordingStorage):
    """RecordingStorage whose get_all counts the storage reads the summary triggers."""

    def __init__(self, records=()):
        super().__init__()
        self.saved = list(records)
        self.reads = 0

    async def get_all(self, filters):
        self.reads += 1
        return [record for record in self.saved if matches(record, filters)]


class ExplodingStorage(RecordingStorage):
    """Fails every summary read with the given error (nothing is cached)."""

    def __init__(self, error):
        super().__init__()
        self.error = error

    async def get_summary(self, date_from, date_to):
        raise self.error


def override_service(storage):
    app.dependency_overrides[get_current_user] = lambda: USER
    app.dependency_overrides[get_insights_service] = lambda: InsightsService(
        storage, USER, ("google_sheets", "s")
    )


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(clock, "today", lambda: TODAY)
    storage = CountingStorage(SAMPLE)
    override_service(storage)
    yield TestClient(app), storage
    app.dependency_overrides.clear()


@pytest.fixture
def error_client(monkeypatch):
    monkeypatch.setattr(clock, "today", lambda: TODAY)

    def build(storage):
        override_service(storage)
        return TestClient(app)

    yield build
    app.dependency_overrides.clear()


def test_defaults_to_the_current_month(client):
    http, _ = client
    response = http.get("/api/v1/insights/summary")

    assert response.status_code == 200
    body = response.json()
    assert body["period"] == {"from": "2026-11-01", "to": "2026-11-30"}  # Bangkok, both ends
    assert [c["currency"] for c in body["currencies"]] == ["THB", "MMK", "USD"]
    thb, mmk, usd = body["currencies"]
    assert (thb["income"], thb["expense"], thb["net"]) == ("0.00", "100.00", "-100.00")
    assert (thb["incomeCount"], thb["expenseCount"]) == (0, 1)
    assert (mmk["expense"], mmk["net"]) == ("5000", "-5000")  # MMK stays whole
    assert (usd["income"], usd["net"]) == ("40.00", "40.00")
    assert body["defaultCurrency"] == "USD"  # the user's default has records in the range
    assert body["skipped"] == 0
    assert datetime.fromisoformat(body["generatedAt"].replace("Z", "+00:00")) is not None  # when storage was read


def test_explicit_range_and_currency_filter(client):
    http, _ = client
    response = http.get("/api/v1/insights/summary",
                        params={"from": "2026-12-01", "to": "2026-12-31", "currency": "THB"})

    assert response.status_code == 200
    body = response.json()
    assert body["period"] == {"from": "2026-12-01", "to": "2026-12-31"}
    (thb,) = body["currencies"]  # only the asked-for currency, even though December has USD
    assert (thb["currency"], thb["income"], thb["expense"], thb["net"]) == ("THB", "0.00", "0.00", "0.00")
    assert body["defaultCurrency"] == "THB"


@pytest.mark.usefixtures("eager_refresh")
def test_cache_serves_every_currency_of_a_range_from_one_read(client):
    http, storage = client
    params = {"from": "2026-11-01", "to": "2026-11-30"}
    http.get("/api/v1/insights/summary", params=params)
    http.get("/api/v1/insights/summary", params={**params, "currency": "THB"})
    assert storage.reads == 1  # the currency filter runs after the cache

    http.get("/api/v1/insights/summary", params={**params, "refresh": True})
    assert storage.reads == 2

    http.get("/api/v1/insights/summary", params={"from": "2026-10-01", "to": "2026-10-31"})
    assert storage.reads == 3  # another range is another cache key


def test_invalidate_clears_the_summary_cache_too(client):
    http, storage = client
    http.get("/api/v1/insights/summary")
    assert storage.reads == 1

    record_cache.invalidate(USER.id)  # what EntryService.on_saved does after a write
    http.get("/api/v1/insights/summary")
    assert storage.reads == 2


@pytest.mark.parametrize("params", [
    {"from": "2026-11-10"},  # one bound only
    {"to": "2026-11-10"},
    {"from": "2026-11-10", "to": "2026-11-01"},  # reversed
    {"currency": "EUR"},
    {"from": "not-a-date", "to": "2026-11-10"},  # FastAPI's own shape
])
def test_rejects_bad_params(client, params):
    http, _ = client
    assert http.get("/api/v1/insights/summary", params=params).status_code == 422


def test_range_errors_are_typed_not_detail(client):
    http, _ = client
    one_bound = http.get("/api/v1/insights/summary", params={"from": "2026-11-01"})
    assert one_bound.json() == {"code": "custom_range_required"}
    reversed_range = http.get("/api/v1/insights/summary",
                              params={"from": "2026-11-10", "to": "2026-11-01"})
    assert reversed_range.json() == {"code": "invalid_range"}
    too_long = http.get("/api/v1/insights/summary",
                        params={"from": "2020-01-01", "to": "2025-12-31"})
    assert too_long.json() == {"code": "range_too_long", "max_days": 366}
    malformed = http.get("/api/v1/insights/summary",
                         params={"from": "nope", "to": "2026-11-01"})
    assert "detail" in malformed.json()


def test_full_leap_year_range_is_allowed(client):
    http, _ = client  # both ends count: Jan 1 – Dec 31 2028 is exactly 366 days
    response = http.get("/api/v1/insights/summary",
                        params={"from": "2028-01-01", "to": "2028-12-31"})
    assert response.status_code == 200
    assert response.json()["currencies"] == []


def test_revoked_grant_maps_to_needs_permission(error_client):
    response = error_client(ExplodingStorage(GooglePermissionError("revoked"))).get(
        "/api/v1/insights/summary"
    )
    assert response.status_code == 403
    assert response.json() == {"code": "needs_permission", "provider": "google_sheets"}


def test_rate_limit_maps_to_503_with_retry_after(error_client):
    response = error_client(ExplodingStorage(StorageRateLimitedError(3.0))).get(
        "/api/v1/insights/summary"
    )
    assert response.status_code == 503
    assert response.json() == {"code": "rate_limited", "retry_after": 3}
    assert response.headers["Retry-After"] == "3"


def test_rate_limit_without_a_delay_has_no_header(error_client):
    response = error_client(ExplodingStorage(StorageRateLimitedError())).get(
        "/api/v1/insights/summary"
    )
    assert response.status_code == 503
    assert response.json() == {"code": "rate_limited", "retry_after": None}
    assert "Retry-After" not in response.headers
