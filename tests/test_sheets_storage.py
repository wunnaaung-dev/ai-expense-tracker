from datetime import date

import httpx

import pytest
from fastapi.testclient import TestClient

from constants.storage_status import (
    STATUS_MISSING,
    STATUS_NEEDS_PERMISSION,
    STATUS_READY,
    STATUS_SCHEMA_BROKEN,
)
from core.dependencies import get_repairable_storage, get_sheets_provisioning_service
from core.security import get_current_user
from main import app
from schemas.expense import EntryFilter, ExpenseData
from services.google.errors import GoogleApiError, GooglePermissionError
from services.google_sheets import column_manager
from services.google_sheets.errors import (
    SheetSchemaBrokenError,
    SpreadsheetMissingError,
)
from services.google_sheets.storage import GoogleSheetsStorage
from services.google_sheets.schema import build_setup_requests, build_spreadsheet_body
from services.storage.errors import (
    RecordNotFoundError,
    StorageRateLimitedError,
    StorageReadError,
    StorageWriteError,
    StorageWriteUncertainError,
)
from tests.fake_google import FakeGoogle
from tests.test_provisioning import FakeUser, StubProvisioning


@pytest.fixture(autouse=True)
def clear_column_cache():
    column_manager.clear_column_cache()
    yield
    column_manager.clear_column_cache()


class StatusLog:
    def __init__(self):
        self.statuses = []

    async def __call__(self, status):
        if not self.statuses or self.statuses[-1] != status:
            self.statuses.append(status)

    @property
    def last(self):
        return self.statuses[-1] if self.statuses else None


@pytest.fixture
async def fake():
    fake = FakeGoogle()
    created = await fake.create_spreadsheet(build_spreadsheet_body())
    sheet_id = created["sheets"][0]["properties"]["sheetId"]
    await fake.batch_update(created["spreadsheetId"], build_setup_requests(sheet_id))
    return fake


@pytest.fixture
def status_log():
    return StatusLog()


@pytest.fixture
def storage(fake, status_log):
    return GoogleSheetsStorage(fake, fake.only().spreadsheet_id, user_id=1, on_status=status_log)


def expense(description, amount=10.0, day=1, **extra):
    return ExpenseData(date=date(2026, 10, day), amount=amount, description=description, **extra)


async def insert(storage, *items):
    results = await storage.insert_many(list(items))
    return [r.data.id for r in results]


async def all_records(storage):
    # Simulates the cache TTL expiring after a user edit.
    storage.invalidate_columns()
    records = await storage.get_all(EntryFilter())
    return {r.description: r for r in records}


# --- basic CRUD ------------------------------------------------------------------

async def test_insert_assigns_uuid_and_writes_typed_cells(storage, fake):
    (record_id,) = await insert(storage, expense("lunch", 120.5, payment_channel="KBank", source="text"))

    row = fake.values_by_header()[0]
    assert row["ID"] == record_id and len(record_id) == 36
    assert row["Date"] == (date(2026, 10, 1) - date(1899, 12, 30)).days  # a real date serial
    assert row["Amount"] == 120.5
    assert row["Type"] == "expense"
    assert row["Payment Channel"] == "KBank"
    assert row["Source"] == "text"


async def test_crud_roundtrip(storage):
    lunch_id, taxi_id = await insert(storage, expense("lunch", day=2), expense("taxi", day=3))

    records = await storage.get_all(EntryFilter())
    assert [r.description for r in records] == ["taxi", "lunch"]  # newest first

    await storage.update(lunch_id, {"amount": 99, "category": "Food", "type": "income"})
    await storage.delete(taxi_id)

    records = await all_records(storage)
    assert list(records) == ["lunch"]
    assert records["lunch"].amount == 99
    assert records["lunch"].category == "Food"
    assert records["lunch"].type == "income"


async def test_get_all_filters_by_date_category_and_search(storage):
    await insert(
        storage,
        expense("Coffee beans", day=1, category="Food"),
        expense("taxi home", day=2, category="Transport"),
        expense("iced coffee", day=3, category="Food"),
        expense("rent", day=4, category="Housing"),
    )
    records = await storage.get_all(EntryFilter(date_from=date(2026, 10, 2), date_to=date(2026, 10, 3)))
    assert [r.description for r in records] == ["iced coffee", "taxi home"]
    records = await storage.get_all(EntryFilter(category="food"))
    assert [r.description for r in records] == ["iced coffee", "Coffee beans"]
    records = await storage.get_all(EntryFilter(search="COFFEE"))
    assert [r.description for r in records] == ["iced coffee", "Coffee beans"]
    records = await storage.get_all(EntryFilter(search="transp"))  # matches the category too
    assert [r.description for r in records] == ["taxi home"]


async def test_get_one_reads_back_the_stored_row(storage):
    (record_id,) = await insert(storage, expense("lunch", 120, day=5, category="Food"))

    record = await storage.get_one(record_id)

    assert record.id == record_id
    assert (record.description, record.amount, record.date, record.category) == ("lunch", 120, date(2026, 10, 5), "Food")
    with pytest.raises(RecordNotFoundError):
        await storage.get_one("no-such-id")


async def test_unknown_record_raises(storage):
    await insert(storage, expense("lunch"))
    with pytest.raises(RecordNotFoundError):
        await storage.update("no-such-id", {"amount": 1})
    with pytest.raises(RecordNotFoundError):
        await storage.delete("no-such-id")


async def test_update_rejects_id_and_unknown_fields(storage):
    (record_id,) = await insert(storage, expense("lunch"))
    with pytest.raises(ValueError):
        await storage.update(record_id, {"id": "other"})
    with pytest.raises(ValueError):
        await storage.update(record_id, {"colour": "red"})


async def test_update_names_the_offending_fields_in_the_message(storage):
    (record_id,) = await insert(storage, expense("lunch"))

    with pytest.raises(ValueError) as error:
        await storage.update(record_id, {"colour": "red"})
    assert str(error.value) == "Cannot update fields: ['colour']"

    with pytest.raises(ValueError) as error:
        await storage.update(record_id, {"id": "other"})
    assert str(error.value) == "Cannot update fields: ['id']"

    with pytest.raises(ValueError) as error:
        await storage.update(record_id, {"amount": 1, "colour": "red", "id": "other"})
    assert str(error.value) == "Cannot update fields: ['colour', 'id']"


def currency_amounts(row):
    """The Amount (THB/MMK/USD) cells of one row, blanks as None."""
    return tuple(row.get(h) or None for h in ("Amount (THB)", "Amount (MMK)", "Amount (USD)"))


async def test_update_amount_rewrites_its_currency_column(storage, fake):
    (record_id,) = await insert(storage, expense("food", 5000, currency="MMK"))

    await storage.update(record_id, {"amount": 7000})  # currency read back from the row

    row = fake.values_by_header()[0]
    assert row["Amount"] == 7000
    assert currency_amounts(row) == (None, 7000, None)


async def test_update_currency_moves_the_amount_to_the_new_column(storage, fake):
    (record_id,) = await insert(storage, expense("food", 5000, currency="MMK"))

    await storage.update(record_id, {"currency": "THB"})

    assert currency_amounts(fake.values_by_header()[0]) == (5000, None, None)


async def test_update_amount_and_currency_together(storage, fake):
    (record_id,) = await insert(storage, expense("food", 5000, currency="MMK"))

    await storage.update(record_id, {"amount": 12.5, "currency": "USD"})

    assert currency_amounts(fake.values_by_header()[0]) == (None, None, 12.5)


async def test_update_of_other_fields_leaves_currency_columns_alone(storage, fake):
    (record_id,) = await insert(storage, expense("food", 5000, currency="MMK"))
    fake.main_tab().set_cell(1, fake.header_index("Amount (MMK)"), 1)  # a user's own edit

    await storage.update(record_id, {"description": "dinner"})

    assert currency_amounts(fake.values_by_header()[0]) == (None, 1, None)


# --- user edits ------------------------------------------------------------------

async def test_header_renamed(storage, fake):
    (record_id,) = await insert(storage, expense("lunch"))
    fake.rename_header("Amount", "Price (THB)")
    fake.rename_header("Description", "What")

    await insert(storage, expense("dinner", 50))
    await storage.update(record_id, {"amount": 75})

    records = await all_records(storage)
    assert records["lunch"].amount == 75
    assert records["dinner"].amount == 50
    assert [row["Price (THB)"] for row in fake.values_by_header()] == [75, 50]


async def test_columns_reordered(storage, fake):
    (record_id,) = await insert(storage, expense("lunch", 10))
    fake.move_column("Amount", 0)
    fake.move_column("ID", 7)

    await insert(storage, expense("dinner", 20))
    await storage.update(record_id, {"description": "brunch"})

    rows = fake.values_by_header()
    assert fake.main_tab().grid()[0][0] == "Amount"
    assert [(r["Description"], r["Amount"]) for r in rows] == [("brunch", 10), ("dinner", 20)]
    records = await all_records(storage)
    assert records["dinner"].amount == 20


async def test_tab_renamed(storage, fake):
    (record_id,) = await insert(storage, expense("lunch"))
    fake.rename_tab("My money")

    await insert(storage, expense("dinner"))
    await storage.delete(record_id)

    assert list(await all_records(storage)) == ["dinner"]


async def test_custom_column_is_preserved(storage, fake):
    (record_id,) = await insert(storage, expense("lunch"))
    fake.insert_column(2, "Notes", fill="keep me")

    await insert(storage, expense("dinner"))
    await storage.update(record_id, {"amount": 33, "description": "late lunch"})

    rows = fake.values_by_header()
    assert rows[0]["Notes"] == "keep me"
    assert rows[0]["Description"] == "late lunch"
    assert rows[1].get("Notes") is None  # new rows leave the user's column blank


async def test_rows_sorted_update_and_delete_hit_right_row(storage, fake):
    a, b, c = await insert(storage, expense("a", 1), expense("b", 2), expense("c", 3))
    fake.sort_rows("Description", reverse=True)  # c, b, a

    await storage.update(a, {"amount": 100})
    await storage.delete(c)

    rows = fake.values_by_header()
    assert [(r["Description"], r["Amount"]) for r in rows] == [("b", 2), ("a", 100)]


async def test_delete_rechecks_row_when_rows_move(storage, fake):
    a, b = await insert(storage, expense("a"), expense("b"))
    original = fake.get_grid_values
    calls = {"n": 0}

    async def sort_after_locate(spreadsheet_id, grid_range):
        values = await original(spreadsheet_id, grid_range)
        calls["n"] += 1
        if calls["n"] == 1:  # the user sorts between our locate and delete
            fake.sort_rows("Description", reverse=True)
        return values

    fake.get_grid_values = sort_after_locate
    await storage.delete(a)

    assert [r["Description"] for r in fake.values_by_header()] == ["b"]


async def test_delete_rechecks_with_an_exact_locate_id_at_sequence(storage, fake):
    """locate → id_at → locate → id_at: one re-check when the row moved, then delete."""
    (a, _) = await insert(storage, expense("a"), expense("b"))
    original = fake.get_grid_values
    reads = {"n": 0}

    async def sort_after_locate(spreadsheet_id, grid_range):
        values = await original(spreadsheet_id, grid_range)
        reads["n"] += 1
        if reads["n"] == 1:  # the user sorts between our locate and the re-check
            fake.sort_rows("Description", reverse=True)
        return values

    fake.get_grid_values = sort_after_locate

    sequence = []
    rows = storage._rows  # locate and its re-check live on the RowManager
    locate, id_at = rows.locate, rows.id_at

    async def spy_locate(record_id, column_map):
        sequence.append("locate")
        return await locate(record_id, column_map)

    async def spy_id_at(sheet_id, row_index, id_index):
        sequence.append("id_at")
        return await id_at(sheet_id, row_index, id_index)

    rows.locate, rows.id_at = spy_locate, spy_id_at

    await storage.delete(a)

    assert sequence == ["locate", "id_at", "locate", "id_at"]
    assert [r["Description"] for r in fake.values_by_header()] == ["b"]


async def test_optional_column_deleted(storage, fake):
    (record_id,) = await insert(storage, expense("lunch", payment_channel="cash"))
    fake.delete_column("Payment Channel")

    await insert(storage, expense("dinner", payment_channel="card"))
    await storage.update(record_id, {"payment_channel": "card", "amount": 5})

    records = await all_records(storage)
    assert records["lunch"].payment_channel is None
    assert records["lunch"].amount == 5
    assert records["dinner"].payment_channel is None


async def test_required_column_deleted_then_repaired(storage, fake, status_log):
    await insert(storage, expense("lunch"))
    fake.delete_column("Amount")

    with pytest.raises(SheetSchemaBrokenError) as error:
        await insert(storage, expense("dinner"))
    assert error.value.missing == ["amount"]
    assert status_log.last == STATUS_SCHEMA_BROKEN

    await storage.repair()
    assert status_log.last == STATUS_READY
    assert fake.main_tab().grid()[0][-1] == "Amount"

    await insert(storage, expense("dinner", 42))
    assert (await all_records(storage))["dinner"].amount == 42


async def test_transactions_tab_deleted_then_repaired(storage, fake, status_log):
    spreadsheet = fake.only()
    old_tab = fake.main_tab()
    spreadsheet.tabs.remove(old_tab)
    spreadsheet.metadata = [m for m in spreadsheet.metadata if m.get("sheet_id") != old_tab.sheet_id]

    with pytest.raises(SheetSchemaBrokenError):
        await storage.get_all(EntryFilter())
    assert status_log.last == STATUS_SCHEMA_BROKEN

    await storage.repair()
    await insert(storage, expense("lunch"))
    assert fake.main_tab().title == "Transactions"
    assert list(await all_records(storage)) == ["lunch"]


async def test_duplicated_tab_writes_go_to_original(storage, fake):
    await insert(storage, expense("lunch"))
    copy_tab = fake.duplicate_tab()

    await insert(storage, expense("dinner"))

    assert [r["Description"] for r in fake.values_by_header()] == ["lunch", "dinner"]
    assert [r["Description"] for r in fake.values_by_header(copy_tab)] == ["lunch"]


async def test_writes_ignore_a_stale_cached_mapping(storage, fake):
    await storage.resolve_columns()  # cached
    fake.move_column("Amount", 0)

    await insert(storage, expense("lunch", 12))

    assert fake.values_by_header()[0]["Amount"] == 12


# --- currency --------------------------------------------------------------------

async def test_currency_roundtrip_keeps_amount(storage, fake):
    await insert(storage, expense("mohinga", 3500, currency="MMK"))

    row = fake.values_by_header()[0]
    assert (row["Amount"], row["Currency"]) == (3500, "MMK")
    record = (await all_records(storage))["mohinga"]
    assert (record.amount, record.currency) == (3500, "MMK")
    validations = [r["setDataValidation"]["rule"]["condition"]["values"] for r in fake.only().other_requests if "setDataValidation" in r]
    assert [{"userEnteredValue": c} for c in ("THB", "MMK", "USD")] in validations


async def test_sheet_without_currency_column_reads_thb_and_adds_it_on_write(storage, fake, status_log):
    await insert(storage, expense("old", currency="USD"))
    fake.delete_column("Currency")  # a sheet created before currencies existed

    records = await all_records(storage)
    assert records["old"].currency == "THB"
    assert status_log.last == STATUS_READY

    await insert(storage, expense("new", currency="USD"))
    assert fake.main_tab().grid()[0][-1] == "Currency"
    records = await all_records(storage)
    assert (records["old"].currency, records["new"].currency) == ("THB", "USD")
    assert status_log.last == STATUS_READY


async def test_repair_adds_currency_column(storage, fake):
    fake.delete_column("Currency")
    await storage.repair()
    assert fake.main_tab().grid()[0][-1] == "Currency"
    assert "currency" in (await storage.resolve_columns(fresh=True)).columns


async def test_get_all_filters_by_currency(storage, fake):
    await insert(
        storage,
        expense("thb", currency="THB", day=1),
        expense("mmk", currency="MMK", day=2),
        expense("usd", currency="USD", day=3),
        expense("blank", day=4),  # no currency cell: counts as THB
    )
    records = await storage.get_all(EntryFilter(currency="THB"))
    assert [r.description for r in records] == ["blank", "thb"]
    records = await storage.get_all(EntryFilter(currency="MMK"))
    assert [r.description for r in records] == ["mmk"]



async def test_get_all_filters_by_type(storage, fake):
    await insert(
        storage,
        expense("lunch", day=1),
        expense("salary", day=2, type="income", category="Salary"),
        expense("bus", day=3),
        expense("gift", day=4, type="income", category="Gift", currency="USD"),
    )
    records = await storage.get_all(EntryFilter(entry_type="expense"))
    assert [r.description for r in records] == ["bus", "lunch"]
    records = await storage.get_all(EntryFilter(entry_type="income"))
    assert [r.description for r in records] == ["gift", "salary"]
    records = await storage.get_all(EntryFilter(currency="USD", entry_type="income"))
    assert [r.description for r in records] == ["gift"]

# --- missing spreadsheet / API failures ------------------------------------------

@pytest.mark.parametrize("how", ["deleted", "trashed"])
async def test_spreadsheet_gone_sets_missing(storage, fake, status_log, how):
    setattr(fake.only(), how, True)

    with pytest.raises(SpreadsheetMissingError):
        await storage.get_all(EntryFilter())
    assert status_log.last == STATUS_MISSING


async def test_rejected_append_is_storage_write_error(storage, fake):
    await storage.resolve_columns()
    fake.fail["batch_update"] = GoogleApiError(409, "conflict")  # a 4xx: nothing was written
    with pytest.raises(StorageWriteError):
        await insert(storage, expense("lunch"))


@pytest.mark.parametrize("error", [
    GoogleApiError(500, "backend error"),
    GoogleApiError(503, "unavailable"),
    GoogleApiError(0, "ReadTimeout: timed out", "TRANSPORT_ERROR"),
])
async def test_append_with_no_clear_answer_may_have_landed(storage, fake, error):
    await storage.resolve_columns()
    fake.fail["batch_update"] = error
    with pytest.raises(StorageWriteUncertainError):
        await insert(storage, expense("lunch"))


@pytest.mark.parametrize("error", [
    GoogleApiError(500, "backend error"),
    GoogleApiError(0, "ConnectError: refused", "TRANSPORT_ERROR"),
])
async def test_failed_read_is_storage_read_error(storage, fake, error):
    await storage.resolve_columns()
    fake.fail["get_grid_values"] = error
    with pytest.raises(StorageReadError):
        await storage.get_all(EntryFilter())


@pytest.mark.parametrize("method, call", [
    ("get_grid_values", lambda storage: storage.get_all(EntryFilter())),
    ("batch_update", lambda storage: insert(storage, expense("lunch"))),
])
async def test_429_on_any_call_is_rate_limited_with_retry_after(storage, fake, method, call):
    await storage.resolve_columns()
    fake.fail[method] = GoogleApiError(429, "slow down", headers=httpx.Headers({"Retry-After": "7"}))
    with pytest.raises(StorageRateLimitedError) as info:
        await call(storage)
    assert info.value.retry_after == 7.0


async def test_403_rate_limit_reason_is_rate_limited_not_permission(storage, fake, status_log):
    await storage.resolve_columns()
    fake.fail["get_grid_values"] = GoogleApiError(403, "Quota exceeded for quota metric", "userRateLimitExceeded")
    with pytest.raises(StorageRateLimitedError):
        await storage.get_all(EntryFilter())
    assert status_log.last != STATUS_NEEDS_PERMISSION


async def test_full_drive_is_a_rejected_write_not_missing_permission(storage, fake, status_log):
    # L7: the message has no "rate" in it, but this is still not the user's grant.
    await storage.resolve_columns()
    fake.fail["batch_update"] = GoogleApiError(403, "The user's Drive storage quota has been exceeded.",
                                               "storageQuotaExceeded")
    with pytest.raises(StorageWriteError):
        await insert(storage, expense("lunch"))
    assert status_log.last != STATUS_NEEDS_PERMISSION


async def test_401_needs_permission(storage, fake, status_log):
    await storage.resolve_columns()
    fake.fail["get_grid_values"] = GoogleApiError(401, "Request had invalid authentication credentials.")
    with pytest.raises(GooglePermissionError):
        await storage.get_all(EntryFilter())
    assert status_log.last == STATUS_NEEDS_PERMISSION


async def test_disabled_api_is_not_treated_as_missing_permission(storage, fake, status_log, caplog):
    await storage.resolve_columns()
    fake.fail["batch_update"] = GoogleApiError(403, "Google Sheets API is disabled.", "SERVICE_DISABLED")
    with pytest.raises(StorageWriteError):
        await insert(storage, expense("lunch"))
    assert status_log.last != STATUS_NEEDS_PERMISSION
    assert "Enable the Google Drive API and Google Sheets API" in caplog.text


async def test_other_403_still_needs_permission(storage, fake, status_log):
    await storage.resolve_columns()
    fake.fail["batch_update"] = GoogleApiError(403, "The caller does not have permission", "PERMISSION_DENIED")
    with pytest.raises(GooglePermissionError):
        await insert(storage, expense("lunch"))
    assert status_log.last == STATUS_NEEDS_PERMISSION


# --- repair endpoint ---------------------------------------------------------------

class StubStorage:
    def __init__(self, error=None):
        self.error = error

    async def repair(self):
        if self.error:
            raise self.error


@pytest.fixture
def client_with_storage():
    def make(storage_stub):
        app.dependency_overrides[get_current_user] = FakeUser
        app.dependency_overrides[get_repairable_storage] = lambda: storage_stub
        app.dependency_overrides[get_sheets_provisioning_service] = lambda: StubProvisioning(STATUS_READY)
        return TestClient(app)

    yield make
    app.dependency_overrides.clear()


def test_repair_endpoint_returns_status(client_with_storage):
    response = client_with_storage(StubStorage()).post("/api/v1/storage/repair")
    assert response.status_code == 200
    assert response.json()["status"] == "ready"


def test_repair_endpoint_maps_missing_spreadsheet(client_with_storage):
    response = client_with_storage(StubStorage(SpreadsheetMissingError("x"))).post("/api/v1/storage/repair")
    assert response.status_code == 409
    assert response.json() == {"code": "storage_missing"}


# --- per-currency amount columns / channel dropdown ---------------------------------

async def test_amount_is_copied_to_its_currency_column_only(storage, fake):
    await insert(storage, expense("lunch", 120.5, currency="THB"), expense("mohinga", 3500, currency="MMK"))

    lunch, mohinga = fake.values_by_header()
    assert (lunch["Amount (THB)"], lunch.get("Amount (MMK)"), lunch.get("Amount (USD)")) == (120.5, None, None)
    assert (mohinga.get("Amount (THB)"), mohinga["Amount (MMK)"]) == (None, 3500)
    records = await all_records(storage)
    assert (records["mohinga"].amount, records["mohinga"].currency) == (3500, "MMK")


async def test_new_sheet_has_channel_dropdown_and_mmk_whole_numbers(fake):
    requests = fake.only().other_requests
    dropdowns = [r["setDataValidation"]["rule"]["condition"]["values"] for r in requests if "setDataValidation" in r]
    assert [{"userEnteredValue": "Cash"}, {"userEnteredValue": "Bank"}] in dropdowns
    patterns = [r["repeatCell"]["cell"]["userEnteredFormat"]["numberFormat"]["pattern"] for r in requests if "repeatCell" in r]
    assert "#,##0" in patterns


async def test_old_sheet_gets_amount_columns_and_new_dropdowns_on_write(storage, fake):
    for header in ("Amount (THB)", "Amount (MMK)", "Amount (USD)"):
        fake.delete_column(header)  # a sheet created before these columns existed
    fake.only().other_requests.clear()

    await insert(storage, expense("taxi", 80, currency="USD", source="manual"))

    assert fake.main_tab().grid()[0][-3:] == ["Amount (THB)", "Amount (MMK)", "Amount (USD)"]
    assert fake.values_by_header()[0]["Amount (USD)"] == 80
    dropdowns = [r["setDataValidation"]["rule"]["condition"]["values"] for r in fake.only().other_requests if "setDataValidation" in r]
    assert [{"userEnteredValue": "Cash"}, {"userEnteredValue": "Bank"}] in dropdowns
    assert {"userEnteredValue": "manual"} in next(v for v in dropdowns if {"userEnteredValue": "text"} in v)

    fake.only().other_requests.clear()
    await insert(storage, expense("bus", 20, currency="USD"))
    assert fake.only().other_requests == []  # the upgrade runs once


async def test_sheet_from_the_previous_schema_is_upgraded_once(storage, fake):
    # A sheet stamped with the old version still has its columns; only the
    # dropdowns that changed since then (Source now allows "import") are stale.
    spreadsheet = fake.only()
    version = next(m for m in spreadsheet.metadata if m["key"] == "et_schema_version")
    version["value"] = "1"
    fake.only().other_requests.clear()

    await insert(storage, expense("lunch", source="import"))

    dropdowns = [
        r["setDataValidation"]["rule"]["condition"]["values"]
        for r in fake.only().other_requests
        if "setDataValidation" in r
    ]
    source_dropdown = next(v for v in dropdowns if {"userEnteredValue": "text"} in v)
    assert {"userEnteredValue": "import"} in source_dropdown
    assert version["value"] == "2"  # stamped by the same batch_update

    fake.only().other_requests.clear()
    await insert(storage, expense("dinner", source="import"))
    assert fake.only().other_requests == []  # the version check now stands down


async def test_a_failed_schema_upgrade_does_not_block_the_write(storage, fake, monkeypatch):
    version = next(m for m in fake.only().metadata if m["key"] == "et_schema_version")
    version["value"] = "1"

    original = fake.batch_update
    calls = {"count": 0}

    async def flaky(spreadsheet_id, requests):
        calls["count"] += 1
        if calls["count"] == 1:  # only the upgrade attempt fails
            raise GoogleApiError(500, "backend error")
        return await original(spreadsheet_id, requests)

    monkeypatch.setattr(fake, "batch_update", flaky)

    ids = await insert(storage, expense("lunch"))  # raises only if the upgrade leaked

    assert ids
    assert version["value"] == "1"  # unstamped: the next resolve tries again


async def test_record_url_points_at_the_row(storage, fake):
    await insert(storage, expense("a"))
    results = await storage.insert_many([expense("b")])

    url = await storage.record_url(results[0].data)

    sheet_id = fake.main_tab().sheet_id
    assert url == f"https://docs.google.com/spreadsheets/d/{fake.only().spreadsheet_id}/edit#gid={sheet_id}&range=3:3"
