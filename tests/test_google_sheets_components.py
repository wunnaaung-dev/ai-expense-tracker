"""Focused tests for the extracted Sheets components: cache, retry, row location.

The end-to-end behaviour lives in test_sheets_storage / test_insights_summary;
this file pins what the split made independently reachable — the column cache
key and its invalidation, the rate-limit delay clamps, the row re-check, and the
legacy `google_sheets_storage` import surface.
"""
import httpx
import pytest

from schemas.expense import EntryFilter
from services.google.errors import GoogleApiError
from services.google_sheets import column_manager, google_sheets_storage, retry as sheets_retry
from services.google_sheets import row_manager
from services.google_sheets.google_sheets_storage import GoogleSheetsStorage, clear_column_cache
from services.google_sheets.layout import ColumnMap
from services.google_sheets.schema import build_setup_requests, build_spreadsheet_body
from services.storage.errors import RecordNotFoundError
from tests.fake_google import FakeGoogle

RECORD_ID = "6f9619ff-8b86-d011-b42d-00c04fc964ff"
COLUMNS = ColumnMap(sheet_id=1, columns={"id": 0, "date": 1})


@pytest.fixture(autouse=True)
def clean_column_cache():
    clear_column_cache()
    yield
    clear_column_cache()


@pytest.fixture
async def fake():
    fake = FakeGoogle()
    created = await fake.create_spreadsheet(build_spreadsheet_body())
    sheet_id = created["sheets"][0]["properties"]["sheetId"]
    await fake.batch_update(created["spreadsheetId"], build_setup_requests(sheet_id))
    return fake


@pytest.fixture
def storage(fake):
    return GoogleSheetsStorage(fake, fake.only().spreadsheet_id, user_id=1)


def count_get_file(fake) -> dict:
    """Wrap the Drive check in a counter, and return it."""
    calls = {"n": 0}
    original = fake.get_file

    async def counting_get_file(file_id):
        calls["n"] += 1
        return await original(file_id)

    fake.get_file = counting_get_file
    return calls


# --- column cache -----------------------------------------------------------------

async def test_clear_column_cache_forces_the_next_resolve_to_refetch(storage, fake):
    await storage.resolve_columns()
    calls = count_get_file(fake)

    await storage.resolve_columns()  # cached
    assert calls["n"] == 0

    clear_column_cache()
    await storage.resolve_columns()
    assert calls["n"] == 1


async def test_invalidate_columns_only_drops_this_users_entry(storage, fake):
    await storage.resolve_columns()
    other_user = GoogleSheetsStorage(fake, fake.only().spreadsheet_id, user_id=2)
    await other_user.resolve_columns()
    calls = count_get_file(fake)

    storage.invalidate_columns()

    await storage.resolve_columns()
    assert calls["n"] == 1  # this user's mapping was dropped
    await other_user.resolve_columns()
    assert calls["n"] == 1  # the other user's survived


async def test_a_400_response_invalidates_the_cached_mapping(storage, fake):
    """A stale mapping (a range that no longer exists) must not be reused."""
    await storage.resolve_columns()
    fake.fail["get_grid_values"] = GoogleApiError(400, "Unable to parse range A1")

    with pytest.raises(GoogleApiError):
        await storage.get_all(EntryFilter())

    calls = count_get_file(fake)
    await storage.resolve_columns()
    assert calls["n"] == 1  # the cache was dropped by the 400


# --- rate limit ------------------------------------------------------------------

def test_rate_limit_delay_uses_the_default_without_a_usable_retry_after():
    assert sheets_retry.rate_limit_delay(GoogleApiError(429, "slow down")) == 1.0
    no_number = httpx.Headers({"Retry-After": "soon"})
    assert sheets_retry.rate_limit_delay(GoogleApiError(429, "slow down", headers=no_number)) == 1.0


def test_rate_limit_delay_is_clamped_between_zero_and_the_cap():
    def retry_after(value):
        return GoogleApiError(429, "slow down", headers=httpx.Headers({"Retry-After": value}))

    assert sheets_retry.rate_limit_delay(retry_after("3")) == 3.0
    assert sheets_retry.rate_limit_delay(retry_after("-5")) == 0.0
    assert sheets_retry.rate_limit_delay(retry_after("999")) == 10.0


# --- row location -----------------------------------------------------------------

async def passthrough(awaitable):
    """The simplest ApiCall: run the Google call exactly as handed over."""
    return await awaitable


class StubRows:
    """An id column reading `id_column`, and an id cell reading `id_cell`.

    The id cell read (locate_verified's re-check) is the one range with an
    endRowIndex; every other read is the whole id column.
    """

    def __init__(self, id_column: list[str], id_cell: str | None = None):
        self.id_column = id_column
        self.id_cell = id_cell
        self.reads = 0

    async def get_grid_values(self, spreadsheet_id, grid_range):
        self.reads += 1
        if "endRowIndex" in grid_range:
            return [[self.id_cell]] if self.id_cell is not None else [[]]
        return [[value] for value in self.id_column]


def rows_for(api) -> row_manager.RowManager:
    """A RowManager over a stub api, with the orchestrator's pass-through call."""
    return row_manager.RowManager(api=api, spreadsheet_id="sheet-1", call=passthrough)


async def test_locate_reads_only_the_id_column():
    api = StubRows(id_column=["other", RECORD_ID])

    assert await rows_for(api).locate(RECORD_ID, COLUMNS) == 2


async def test_locate_raises_when_no_row_carries_the_id():
    api = StubRows(id_column=["other"])

    with pytest.raises(RecordNotFoundError):
        await rows_for(api).locate(RECORD_ID, COLUMNS)


async def test_locate_verified_accepts_a_row_that_still_holds_the_record():
    api = StubRows(id_column=["other", RECORD_ID], id_cell=RECORD_ID)

    assert await rows_for(api).locate_verified(RECORD_ID, COLUMNS) == 2
    assert api.reads == 2  # one locate plus one re-check


async def test_locate_verified_rechecks_once_then_gives_up():
    """The row moved between locating and deleting: locate succeeds, the re-check never does."""
    api = StubRows(id_column=[RECORD_ID], id_cell="someone-else")

    with pytest.raises(RecordNotFoundError):
        await rows_for(api).locate_verified(RECORD_ID, COLUMNS)

    assert api.reads == 4  # locate + re-check, twice


# --- backward-compatible imports --------------------------------------------------

def test_legacy_module_reexports_the_implementation():
    from services.google_sheets import storage as storage_module

    assert google_sheets_storage.GoogleSheetsStorage is storage_module.GoogleSheetsStorage
    assert google_sheets_storage.clear_column_cache is column_manager.clear_column_cache
    assert google_sheets_storage.SUMMARY_FIELDS == storage_module.SUMMARY_FIELDS
    assert google_sheets_storage.StatusCallback is storage_module.StatusCallback


@pytest.mark.parametrize(
    "name",
    [
        "SHEETS_EPOCH",
        "_field_value",
        "_parse_amount",
        "_parse_date",
        "_parse_row",
        "_to_cell",
        "_to_raw",
        "_columns_on",
        "_sheet_ids",
        "_schema_version",
        "_rate_limit_delay",
        "_pause",
        "_noop_status",
        "ColumnMap",
        "DATA_START",
        "grid_range",
        "MAX_RATE_LIMIT_DELAY",
        "DEFAULT_RATE_LIMIT_DELAY",
        "clear_column_cache",
        "GoogleSheetsStorage",
    ],
)
def test_every_old_import_path_still_resolves(name):
    assert getattr(google_sheets_storage, name) is not None
