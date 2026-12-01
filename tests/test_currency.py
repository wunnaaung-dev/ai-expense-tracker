from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from core.dependencies import get_storage_service, get_storage_tag
from core.security import get_current_user
from main import app
from schemas.expense import EntryFilter, ExpenseData
from services.entries.entry_defaults import EntryDefaults
from services.extraction.gemini_extractor import _currency
from services.notion.notion_storage_service import NotionStorageService
from services.notion.property_config import build_properties, parse_notion_page
from tests.notion_fixtures import FIELD_IDS, add_properties, ds_properties, schema, with_ids

SCHEMA = schema()
from tests.test_entries import FakeExtractor, entry_from, entry_service
from tests.test_expense_schema import RecordingStorage


def expense(description="lunch", currency=None):
    return ExpenseData(date=date(2026, 10, 1), amount=3500, description=description, currency=currency)


# --- schema / extraction --------------------------------------------------------

@pytest.mark.parametrize("code", ["THB", "MMK", "USD"])
def test_supported_currencies_accepted(code):
    assert expense(currency=code).currency == code


def test_unsupported_currency_rejected():
    with pytest.raises(ValidationError):
        expense(currency="EUR")


@pytest.mark.parametrize("raw, expected", [("MMK", "MMK"), (" mmk ", "MMK"), ("EUR", None), (None, None), (5, None)])
def test_gemini_currency_is_normalised(raw, expected):
    assert _currency(raw) == expected


# --- EntryDefaults --------------------------------------------------------------

def defaults(currency="THB", channel="Cash"):
    return EntryDefaults(SimpleNamespace(default_currency=currency, default_payment_channel=channel))


def test_detected_currency_is_kept():
    assert defaults(currency="USD").currency("MMK") == ("MMK", "detected")


@pytest.mark.parametrize("detected", [None, "EUR"])
def test_missing_currency_uses_default(detected):
    assert defaults(currency="USD").currency(detected) == ("USD", "default")


def test_detected_channel_is_kept():
    assert defaults(channel="Bank").payment_channel("Cash") == ("Cash", "detected")


@pytest.mark.parametrize("detected", [None, "KBZPay app"])
def test_missing_channel_uses_default(detected):
    assert defaults(channel="Bank").payment_channel(detected) == ("Bank", "default")


async def test_saving_never_changes_the_default_currency():
    # "Mohinga 3,500 Ks" -> MMK detected and saved; "Lunch 120" (no signal) still gets the setting.
    service, db, user = entry_service(FakeExtractor(expense("Mohinga", currency="MMK")), currency="THB")
    first = await service.extract_text("expense", "Mohinga 3,500 Ks")
    assert (first.drafts[0].currency, first.drafts[0].currency_source) == ("MMK", "detected")

    await service.save(entry_from(first.drafts[0]), RecordingStorage())
    assert (user.default_currency, db.commits) == ("THB", 0)

    service.text_extraction = FakeExtractor(expense("Lunch"))
    second = await service.extract_text("expense", "Lunch 120")
    assert (second.drafts[0].currency, second.drafts[0].currency_source) == ("THB", "default")


# --- Notion ---------------------------------------------------------------------

def test_notion_writes_currency_and_old_pages_read_as_thb():
    properties = build_properties(expense(currency="MMK"), SCHEMA)
    assert properties[FIELD_IDS["currency"]] == {"select": {"name": "MMK"}}

    # A page as Notion returns it: keyed by (any) name, each value carrying its id.
    page = {"properties": {f"prop {pid}": {**value, "id": pid} for pid, value in properties.items()}}
    assert parse_notion_page(page, SCHEMA).currency == "MMK"

    del page["properties"][f"prop {FIELD_IDS['currency']}"]
    assert parse_notion_page(page, SCHEMA).currency == "THB"
    page["properties"]["Currency"] = {"id": FIELD_IDS["currency"], "select": None}
    assert parse_notion_page(page, SCHEMA).currency == "THB"


class FakeDataSources:
    def __init__(self, properties, pages=()):
        self.properties = properties
        self.pages = list(pages)
        self.updates = []
        self.queries = []

    async def retrieve(self, data_source_id):
        return {"properties": dict(self.properties)}

    async def update(self, data_source_id, properties):
        self.updates.append(properties)
        add_properties(self.properties, properties)

    async def query(self, data_source_id, **body):
        self.queries.append(body)
        return {"results": list(self.pages), "next_cursor": None}


class FakePages:
    def __init__(self):
        self.created = []

    async def create(self, parent, properties):
        self.created.append(properties)
        return {"id": f"page-{len(self.created)}"}


def notion_with(properties, pages=()):
    service = NotionStorageService(token="t", database_id="db")
    service._data_source_id = "ds"
    service.client = SimpleNamespace(data_sources=FakeDataSources(properties, pages), pages=FakePages())
    return service


def notion_page(page_id, currency=None, entry_type=None):
    properties = {"Amount": {"number": 10}, "Date": {"date": {"start": "2026-10-22"}}}
    if currency is not None:
        properties["Currency"] = {"select": {"name": currency}}
    if entry_type is not None:
        properties["Type"] = {"select": {"name": entry_type}}
    return {"id": page_id, "properties": with_ids(properties)}


async def test_notion_adds_missing_currency_property_on_write():
    service = notion_with(ds_properties("description", "amount", "date"))
    await service.insert_many([expense(currency="USD")])
    assert list(service.client.data_sources.updates[0]) == ["Category", "Currency", "Type", "Sati ID"]
    assert service.client.pages.created[0]["new-Currency"] == {"select": {"name": "USD"}}

    await service.insert_many([expense(currency="USD")])
    assert len(service.client.data_sources.updates) == 1


async def test_notion_filters_currency_and_type_after_reading():
    # Not pushed down to Notion (select equals is case-sensitive); option names match case-insensitively.
    service = notion_with(ds_properties(), pages=[
        notion_page("mmk-income", currency="mmk", entry_type="Income"),
        notion_page("thb-expense", currency="THB", entry_type="expense"),
        notion_page("legacy"),  # no currency / type: THB expense
    ])

    mmk = await service.get_all(EntryFilter(currency="MMK", entry_type="income"))
    thb = await service.get_all(EntryFilter(currency="THB"))
    expenses = await service.get_all(EntryFilter(entry_type="expense"))

    assert [r.id for r in mmk] == ["mmk-income"]
    assert sorted(r.id for r in thb) == ["legacy", "thb-expense"]
    assert sorted(r.id for r in expenses) == ["legacy", "thb-expense"]
    assert all("filter" not in query for query in service.client.data_sources.queries)


async def test_notion_without_currency_or_type_property_is_all_thb_expense():
    service = notion_with(ds_properties("description", "amount", "date"), pages=[notion_page("p-1")])
    assert await service.get_all(EntryFilter(currency="USD")) == []
    assert await service.get_all(EntryFilter(entry_type="income")) == []
    assert [r.id for r in await service.get_all(EntryFilter(currency="THB", entry_type="expense"))] == ["p-1"]


async def test_notion_unknown_currency_option_is_skipped(caplog):
    service = notion_with(ds_properties(), pages=[notion_page("eur", currency="EUR"), notion_page("ok")])
    assert [r.id for r in await service.get_all(EntryFilter())] == ["ok"]
    assert "eur" in caplog.text

# --- router ---------------------------------------------------------------------

def test_list_rejects_unknown_currency_filter():
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, default_currency="THB")
    app.dependency_overrides[get_storage_service] = RecordingStorage
    app.dependency_overrides[get_storage_tag] = lambda: ("google_sheets", "sheet-1")
    try:
        response = TestClient(app).get("/api/v1/expense", params={"currency": "EUR"})
        assert response.status_code == 422
    finally:
        app.dependency_overrides.clear()


class TypeRecordingStorage(RecordingStorage):
    calls = []

    async def get_all(self, filters):
        self.calls.append((filters.currency, filters.entry_type))
        return [
            ExpenseData(date=date(2026, 10, 1), amount=100, description="lunch", currency="THB", type="expense"),
            ExpenseData(date=date(2026, 10, 1), amount=200, description="salary", currency="THB", type="income"),
        ]


@pytest.mark.parametrize("path, entry_type", [
    ("/api/v1/expense", "expense"),
    ("/api/v1/income", "income"),
])
def test_list_routes_filter_by_type(path, entry_type):
    TypeRecordingStorage.calls = []
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, default_currency="THB")
    app.dependency_overrides[get_storage_service] = TypeRecordingStorage
    app.dependency_overrides[get_storage_tag] = lambda: ("google_sheets", "sheet-1")
    try:
        response = TestClient(app).get(path, params={"currency": "THB"})
        assert response.status_code == 200
        content = response.json()["content"]
        assert len(content) == 1 and content[0]["type"] == entry_type
        # One unfiltered read is shared by both routes; the type filter is applied to it.
        assert TypeRecordingStorage.calls == [(None, None)]
        assert TestClient(app).get(path, params={"currency": "EUR"}).status_code == 422
    finally:
        app.dependency_overrides.clear()
