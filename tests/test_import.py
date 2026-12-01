"""The import endpoints and the pure rules behind them.

The endpoint tests drive the real router with fakes in place of Gemini, the
dedup table and the user's storage; the parser/mapping/rows tests at the
bottom cover each pure rule on its own.
"""
import io
import json
from datetime import date, datetime
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from core.dependencies import get_import_service, get_storage_service
from core.security import get_current_user
from main import app
from schemas.expense import BatchResult, EntryFilter, ExpenseData
from schemas.imports import ImportEntryCreate, ImportHeader, ImportMapping, MAX_COMMIT_ROWS
from services.dedup.hash_checker import DuplicateChecker
from services.entries.entry_defaults import EntryDefaults
from services.importer.abstract_mapping_strategy import ColumnMappingStrategy
from services.importer.errors import ImportInvalidMappingError, ImportTooManyRowsError
from services.importer.import_service import MAX_AI_CATEGORY_VALUES, ImportService
from services.importer.mapping import (
    detect_currency,
    field_for_header,
    map_columns,
    match_category,
    resolve_type,
)
from services.importer.parser import (
    MAX_COLUMNS,
    MAX_IMPORT_ROWS,
    MAX_SCANNED_ROWS,
    extension_of,
    parse_file,
)
from services.importer.rows import column_decimal, detect_date_order, parse_amount
from services.storage import record_cache
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.errors import RecordNotFoundError, StorageNotReadyError, StorageWriteError
from tests.test_entries import FakeDedup


# --- fakes and helpers ---------------------------------------------------------------


class FakeMapping(ColumnMappingStrategy):
    """The AI's two calls, scripted: what to answer, and whether to blow up."""

    def __init__(self, suggest=None, classify=None, fail_suggest=False, fail_classify=False):
        self.suggest = suggest or {}
        self.classify = classify or {}
        self.fail_suggest = fail_suggest
        self.fail_classify = fail_classify
        self.suggest_calls = []  # (headers, samples, missing) per call
        self.classify_calls = []  # (values, entry_type) per call

    async def suggest_columns(self, headers, samples, missing):
        self.suggest_calls.append((list(headers), [list(row) for row in samples], list(missing)))
        if self.fail_suggest:
            raise RuntimeError("Gemini is down")
        return dict(self.suggest)

    async def classify_categories(self, values, entry_type):
        self.classify_calls.append((list(values), entry_type))
        if self.fail_classify:
            raise RuntimeError("Gemini is down")
        return dict(self.classify)


class ImportStorage(StorageStrategy):
    """The user's backend in memory: it can fail a whole chunk or single rows."""

    def __init__(self, fail=False, fail_first=0):
        self.saved = []
        self.fail = fail  # every insert raises
        self.fail_first = fail_first  # the first N rows of a chunk come back failed

    async def insert_many(self, items):
        if self.fail:
            raise StorageWriteError("the sheet is gone")
        results = []
        for index, item in enumerate(items):
            if index < self.fail_first:
                results.append(BatchResult(filename="", status="failed", error="quota exceeded"))
                continue
            stored = item.model_copy(update={"id": f"r{len(self.saved) + 1}"})
            self.saved.append(stored)
            results.append(BatchResult(filename="", status="success", data=stored))
        return results

    async def get_all(self, filters: EntryFilter):
        return list(self.saved)

    async def get_one(self, record_id: str) -> ExpenseData:
        raise RecordNotFoundError(record_id)

    async def update(self, record_id: str, changes: dict) -> None:
        raise RecordNotFoundError(record_id)

    async def delete(self, record_id: str) -> None:
        raise RecordNotFoundError(record_id)

    async def record_url(self, record: ExpenseData):
        return f"https://storage.test/{record.id}"


class CacheStorage:
    """Just enough of a backend for record_cache's read-through behaviour."""

    def __init__(self):
        self.records = []

    async def get_all(self, filters: EntryFilter):
        return list(self.records)


def import_service(mapping=None, dedup=None, on_saved=None) -> ImportService:
    user = SimpleNamespace(id=1, default_currency="THB", default_payment_channel="Cash")
    return ImportService(
        mapping_strategy=mapping or FakeMapping(),
        dedup=dedup or FakeDedup(),
        defaults=EntryDefaults(user),
        on_saved=on_saved,
    )


def csv_text(*rows) -> bytes:
    """Build a CSV from tuples of cells; quote cells yourself when they hold commas."""
    return "\n".join(",".join(row) for row in rows).encode("utf-8")


def xlsx_text(*rows) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    for row in rows:
        sheet.append(list(row))
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()


def preview(http, content, name="sheet.csv", mapping=None):
    files = {"file": (name, content, "text/csv")}
    data = {} if mapping is None else {"mapping": mapping if isinstance(mapping, str) else json.dumps(mapping)}
    return http.post("/api/v1/import/preview", files=files, data=data)


def commit(http, entries):
    return http.post("/api/v1/import/commit", json={"entries": entries})


def entry(**overrides) -> dict:
    """One commit row, in the shape the preview sends back."""
    payload = {
        "type": "expense",
        "amount": 100.0,
        "currency": "THB",
        "date": "2025-11-05",
        "category": "Food",
        "description": "Lunch",
        "payment_channel": "Cash",
        "source": "import",
        "occurrence": 0,
    }
    payload.update(overrides)
    return payload


def row_hash_for(payload: dict) -> str:
    return DuplicateChecker.compute_row_hash(ImportEntryCreate(**payload), payload["occurrence"])


VALID_CSV = csv_text(
    ("Date", "Amount", "Description", "Category"),
    ("14/11/2025", "120.50", "Lunch", "Food"),
    ("13/11/2025", "50", "BTS ride", "Transport"),
)


@pytest.fixture
def client():
    storage = ImportStorage()
    service = import_service()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, default_currency="THB")
    app.dependency_overrides[get_import_service] = lambda: service
    app.dependency_overrides[get_storage_service] = lambda: storage
    yield TestClient(app), service, storage
    app.dependency_overrides.clear()


# --- upload guards -------------------------------------------------------------------


@pytest.mark.parametrize("name", ["sheet.xls", "sheet.txt", "sheet.xlsx.bak"])
def test_preview_rejects_an_unsupported_extension(client, name):
    http, service, _ = client
    response = preview(http, b"Date,Amount\n1,2", name=name)
    assert response.status_code == 415
    assert response.json() == {"code": "import_unsupported_format"}
    assert service.mapping_strategy.suggest_calls == []  # rejected before any work


def test_preview_rejects_a_file_over_the_size_limit(client):
    http, service, _ = client
    oversize = b"x" * (5 * 1024 * 1024 + 1)
    response = preview(http, oversize, name="big.csv")
    assert response.status_code == 413
    body = response.json()
    assert body["code"] == "import_too_large"
    assert body["max"] == 5 * 1024 * 1024
    assert service.mapping_strategy.suggest_calls == []


def test_preview_accepts_a_file_exactly_at_the_size_limit(client):
    http, _, _ = client
    limit = 5 * 1024 * 1024
    chunk = b"x" * 1000 + b","  # many small cells: one giant field trips CSV's own limit
    at_limit = (chunk * (limit // len(chunk) + 1))[:limit]
    assert len(at_limit) == limit
    response = preview(http, at_limit, name="big.csv")
    # Past the size check: the parser is what rejects this one, not the guard.
    assert response.status_code == 422
    assert response.json()["code"] == "import_no_header"


def test_preview_rejects_a_corrupt_xlsx(client):
    http, _, _ = client
    response = preview(http, b"this is not a zip archive", name="broken.xlsx")
    assert response.status_code == 400
    assert response.json()["code"] == "import_unreadable"


def test_preview_needs_a_recognisable_header(client):
    http, _, _ = client
    response = preview(http, b"foo,bar\n1,2")
    assert response.status_code == 422
    assert response.json()["code"] == "import_no_header"


@pytest.mark.parametrize("mapping", ["not json", '{"columns": {"date": "x"}}', '{"header_row": "first"}'])
def test_preview_rejects_a_malformed_mapping(client, mapping):
    http, _, _ = client
    response = preview(http, VALID_CSV, mapping=mapping)
    assert response.status_code == 422
    assert response.json()["code"] == "import_invalid_mapping"


def test_preview_rejects_a_column_index_past_the_end_of_the_file(client):
    http, _, _ = client
    response = preview(http, VALID_CSV, mapping={"columns": {"date": 99}})
    assert response.status_code == 422
    assert response.json()["code"] == "import_invalid_mapping"


# --- mapping ---------------------------------------------------------------------------


def test_preview_auto_maps_synonym_headers_and_validates_rows(client):
    http, service, _ = client
    response = preview(http, VALID_CSV)
    assert response.status_code == 200
    body = response.json()

    assert body["header_row"] == 1
    assert [header["name"] for header in body["headers"]] == ["Date", "Amount", "Description", "Category"]
    assert body["mapping"]["columns"] == {"date": 0, "amount": 1, "description": 2, "category": 3}
    assert body["mapping"]["date_order"] == "DMY"  # 14/11 settles it
    assert body["mapping_source"]["date"] == "synonym"
    assert body["mapping_source"]["type"] == "none"
    assert body["summary"] == {"total": 2, "valid": 2, "warning": 0, "error": 0, "duplicate": 0}

    first = body["rows"][0]
    assert first["status"] == "valid"
    assert first["draft"] == {
        "type": "expense",
        "amount": 120.5,
        "currency": "THB",
        "date": "2025-11-14",
        "category": "Food",
        "description": "Lunch",
        "payment_channel": "Cash",
        "source": "import",
    }
    assert first["raw"]["Amount"] == "120.50"
    assert body["rows"][1]["draft"]["category"] == "Transportation"  # a synonym, not the raw text
    # The effective value maps the server applied, ready for the UI to show.
    assert body["value_maps"]["category"] == {"food": "Food", "transport": "Transportation"}
    assert service.mapping_strategy.suggest_calls == []
    assert service.mapping_strategy.classify_calls == []


def test_a_user_supplied_mapping_maps_the_columns(client):
    http, service, _ = client
    # Two synonym headers (Price, Notes) get the row read at all; the date is the user's.
    content = csv_text(
        ("When", "Price", "Notes"),
        ("05/11/2025", "120", "Lunch"),
    )
    response = preview(http, content, mapping={"columns": {"date": 0}})
    assert response.status_code == 200
    body = response.json()
    assert body["mapping_source"]["date"] == "user"
    assert body["mapping_source"]["amount"] == "synonym"
    assert body["rows"][0]["status"] == "valid"
    assert body["rows"][0]["draft"]["date"] == "2025-11-05"
    assert service.mapping_strategy.suggest_calls == []  # nothing left for the AI to guess


# --- the AI, best-effort both times ----------------------------------------------------


def test_preview_asks_the_ai_for_unmapped_columns_with_three_samples(client):
    http, service, _ = client
    service.mapping_strategy = FakeMapping(suggest={"date": 0, "amount": 1, "description": 2})
    # Category/Payment pass the header gate; When/Charge/Narrative are the AI's to place.
    content = csv_text(
        ("When", "Charge", "Narrative", "Category", "Payment"),
        ("2025-11-05", "120", "Lunch", "Food", "Cash"),
        ("2025-11-06", "50", "Bus", "Transport", "Cash"),
        ("2025-11-07", "75", "Coffee", "Food", "Cash"),
        ("2025-11-08", "90", "Dinner", "Food", "Cash"),  # a fourth row the AI never sees
    )
    response = preview(http, content)
    assert response.status_code == 200
    body = response.json()

    headers, samples, missing = service.mapping_strategy.suggest_calls[0]
    assert headers == ["When", "Charge", "Narrative", "Category", "Payment"]
    assert missing == ["date", "amount", "description"]
    assert len(samples) == 3
    assert samples[0] == ["2025-11-05", "120", "Lunch", "Food", "Cash"]

    assert body["mapping_source"]["date"] == "ai"
    assert body["mapping_source"]["amount"] == "ai"
    # The AI's date column still gets its order detected: YMD, not the DMY default.
    assert body["mapping"]["date_order"] == "YMD"
    assert body["summary"] == {"total": 4, "valid": 4, "warning": 0, "error": 0, "duplicate": 0}


def test_a_failed_column_suggestion_never_fails_the_preview(client):
    http, service, _ = client
    service.mapping_strategy = FakeMapping(fail_suggest=True)
    content = csv_text(
        ("When", "Charge", "Narrative", "Category", "Payment"),
        ("2025-11-05", "120", "Lunch", "Food", "Cash"),
    )
    response = preview(http, content)
    assert response.status_code == 200
    body = response.json()
    assert body["mapping_source"]["date"] == "none"
    assert body["summary"]["error"] == 1  # the rows say which column is missing
    issue = body["rows"][0]["issues"][0]
    assert issue["code"] == "column_missing"
    assert issue["field"] == "date"


def test_the_ai_classifies_only_values_the_local_rules_missed(client):
    http, service, _ = client
    service.mapping_strategy = FakeMapping(classify={"coffee runs": "Food"})
    content = csv_text(
        ("Date", "Amount", "Description", "Category"),
        ("05/11/2025", "120", "Lunch", "Food"),
        ("05/11/2025", "75", "Coffee", "Coffee runs"),
    )
    response = preview(http, content)
    assert response.status_code == 200
    body = response.json()
    assert service.mapping_strategy.classify_calls == [(["Coffee runs"], "expense")]
    assert body["rows"][1]["draft"]["category"] == "Food"
    assert body["rows"][1]["status"] == "valid"
    assert body["value_maps"]["category"]["coffee runs"] == "Food"


def test_a_failed_category_classification_falls_back_to_general(client):
    http, service, _ = client
    service.mapping_strategy = FakeMapping(fail_classify=True)
    content = csv_text(
        ("Date", "Amount", "Description", "Category"),
        ("05/11/2025", "75", "Coffee", "Coffee runs"),
    )
    response = preview(http, content)
    assert response.status_code == 200  # best-effort: never a 5xx
    row = response.json()["rows"][0]
    assert row["status"] == "warning"
    assert row["draft"]["category"] == "General"
    assert row["issues"][0]["code"] == "category_defaulted"


def test_a_user_value_override_beats_the_ai(client):
    http, service, _ = client
    service.mapping_strategy = FakeMapping(classify={"coffee runs": "Food"})
    content = csv_text(
        ("Date", "Amount", "Description", "Category"),
        ("05/11/2025", "75", "Coffee", "Coffee runs"),
    )
    mapping = {"value_maps": {"category": {"coffee runs": "Shopping"}}}
    response = preview(http, content, mapping=mapping)
    assert response.status_code == 200
    body = response.json()
    assert body["rows"][0]["draft"]["category"] == "Shopping"
    assert body["value_maps"]["category"]["coffee runs"] == "Shopping"
    assert service.mapping_strategy.classify_calls == []  # the AI was never needed


def test_the_ai_gets_at_most_100_category_values(client):
    http, service, _ = client
    service.mapping_strategy = FakeMapping()
    rows = [("Date", "Amount", "Description", "Category")]
    rows += [("05/11/2025", "10", f"Item {i}", f"cat{i}") for i in range(MAX_AI_CATEGORY_VALUES + 50)]
    response = preview(http, csv_text(*rows))
    assert response.status_code == 200

    assert len(service.mapping_strategy.classify_calls) == 1
    values, entry_type = service.mapping_strategy.classify_calls[0]
    assert len(values) == MAX_AI_CATEGORY_VALUES
    assert values[0] == "cat0"
    assert entry_type == "expense"

    # The values past the cap still land on General with a warning, never an error.
    summary = response.json()["summary"]
    assert summary["error"] == 0
    assert summary["warning"] == MAX_AI_CATEGORY_VALUES + 50


# --- values, dates and types ------------------------------------------------------------


def test_amount_cells_carry_their_own_currency_and_sign(client):
    http, _, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("05/11/2025", '"฿1,200.50"', "Lunch"),
        ("05/11/2025", "5000 Ks", "Market"),
        ("05/11/2025", "(120)", "Refund"),
    )
    response = preview(http, content)
    assert response.status_code == 200
    body = response.json()

    assert [row["draft"]["amount"] for row in body["rows"]] == [1200.5, 5000.0, 120.0]
    assert [row["draft"]["currency"] for row in body["rows"]] == ["THB", "MMK", "THB"]
    assert body["rows"][2]["status"] == "warning"  # parentheses: stored as its absolute value
    assert body["rows"][2]["issues"][0]["code"] == "amount_negative_abs"
    assert body["summary"] == {"total": 3, "valid": 2, "warning": 1, "error": 0, "duplicate": 0}


def test_sign_mode_reads_the_type_from_the_amount(client):
    http, _, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("05/11/2025", "-50", "Money back"),
        ("05/11/2025", "80", "Salary"),
    )
    response = preview(http, content, mapping={"type_mode": "sign"})
    assert response.status_code == 200
    rows = response.json()["rows"]
    assert rows[0]["draft"]["type"] == "expense"
    assert rows[0]["draft"]["amount"] == 50.0
    assert rows[0]["status"] == "valid"  # the sign became the type, not a warning
    assert rows[1]["draft"]["type"] == "income"
    assert rows[1]["status"] == "valid"


def test_an_mmk_amount_with_decimals_is_a_row_error(client):
    http, _, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("05/11/2025", "120.5 Ks", "Tea"),
    )
    response = preview(http, content)
    assert response.status_code == 200
    row = response.json()["rows"][0]
    assert row["status"] == "error"  # MMK has no decimal places; the request itself is fine
    assert row["draft"] is None
    assert row["issues"][0]["code"] == "entry_invalid"


def test_dates_are_read_in_every_shape_the_sheet_uses(client):
    http, _, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("14/11/2569", "100", "Buddhist Era"),
        ("46000", "100", "Excel serial"),
        ("05/11/2025", "100", "Plain date"),
    )
    response = preview(http, content)
    assert response.status_code == 200
    body = response.json()
    assert [row["draft"]["date"] for row in body["rows"]] == [
        "2026-11-14",  # 2569 BE - 543
        "2025-12-09",  # serial 46000 from Excel's day-0
        "2025-11-05",
    ]
    assert body["summary"]["valid"] == 3


def test_a_native_excel_date_cell_needs_no_parsing(client):
    http, _, _ = client
    content = xlsx_text(
        ("Date", "Amount", "Description"),
        (datetime(2025, 11, 5), 120.5, "Lunch"),
    )
    response = preview(http, content, name="sheet.xlsx")
    assert response.status_code == 200
    body = response.json()
    assert body["sheets"] == ["Sheet"]
    assert body["sheet"] == "Sheet"
    row = body["rows"][0]
    assert row["status"] == "valid"
    assert row["draft"]["date"] == "2025-11-05"
    assert row["draft"]["amount"] == 120.5


def test_a_far_future_date_warns_but_still_imports(client):
    http, _, _ = client
    content = csv_text(("Date", "Amount", "Description"), ("01/01/2030", "100", "Prepaid"))
    response = preview(http, content)
    row = response.json()["rows"][0]
    assert row["status"] == "warning"
    assert row["issues"][0]["code"] == "date_in_future"
    assert row["draft"]["date"] == "2030-01-01"


def test_an_explicit_date_order_overrides_detection(client):
    http, _, _ = client
    content = csv_text(("Date", "Amount", "Description"), ("05/11/2025", "100", "Lunch"))
    response = preview(http, content, mapping={"date_order": "MDY"})
    body = response.json()
    assert body["mapping"]["date_order"] == "MDY"
    assert body["rows"][0]["draft"]["date"] == "2025-05-11"


# --- duplicates -------------------------------------------------------------------------


def test_identical_rows_in_one_file_keep_their_own_occurrence(client):
    http, _, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("05/11/2025", "100", "Lunch"),
        ("05/11/2025", "100", "Lunch"),
    )
    response = preview(http, content)
    rows = response.json()["rows"]
    assert [row["occurrence"] for row in rows] == [0, 1]
    assert [row["status"] for row in rows] == ["valid", "valid"]
    assert response.json()["summary"]["valid"] == 2


def test_a_row_already_imported_is_marked_duplicate(client):
    http, service, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("05/11/2025", "100", "Lunch"),
        ("05/11/2025", "100", "Lunch"),
    )
    first = preview(http, content).json()
    service.dedup.hashes.add(row_hash_for(first["rows"][0]["draft"] | {"occurrence": 0}))

    second = preview(http, content).json()
    # Only the first copy is already in: its occurrence-1 twin still imports.
    assert [row["status"] for row in second["rows"]] == ["duplicate", "valid"]
    assert second["summary"]["duplicate"] == 1


def test_duplicate_status_beats_a_warning(client):
    http, service, _ = client
    content = csv_text(("Date", "Amount", "Description"), ("05/11/2025", "(120)", "Refund"))
    first = preview(http, content).json()
    assert first["rows"][0]["status"] == "warning"
    service.dedup.hashes.add(row_hash_for(first["rows"][0]["draft"] | {"occurrence": 0}))

    second = preview(http, content).json()
    assert second["rows"][0]["status"] == "duplicate"


# --- commit ------------------------------------------------------------------------------


def test_commit_writes_one_chunk_with_201(client):
    http, service, storage = client
    response = commit(http, [entry(), entry(description="Bus")])
    assert response.status_code == 201
    body = response.json()
    assert body["summary"] == {"success": 2, "failed": 0, "duplicate": 0}
    assert [result["status"] for result in body["results"]] == ["success", "success"]
    assert body["results"][0]["storage_url"] == "https://storage.test/r1"
    assert len(storage.saved) == 2
    assert storage.saved[0].source == "import"
    assert len(service.dedup.hashes) == 2  # both rows are claimed for good


def test_commit_requires_between_one_and_100_rows(client):
    http, _, storage = client
    too_few = commit(http, [])
    too_many = commit(http, [entry(description=f"Row {i}") for i in range(MAX_COMMIT_ROWS + 1)])
    assert too_few.status_code == 422
    assert too_many.status_code == 422  # FastAPI's own body validation, before the handler
    assert storage.saved == []


def test_commit_marks_a_row_that_was_already_imported(client):
    http, service, storage = client
    service.dedup.hashes.add(row_hash_for(entry()))
    response = commit(http, [entry()])
    assert response.status_code == 201
    assert response.json()["summary"] == {"success": 0, "failed": 0, "duplicate": 1}
    assert storage.saved == []  # the claim failed, so nothing was written


def test_commit_rejects_the_same_row_twice_in_one_chunk(client):
    http, service, storage = client
    response = commit(http, [entry(), entry()])
    assert response.status_code == 422
    assert response.json()["code"] == "import_duplicate_row"
    assert service.dedup.hashes == set()  # rejected before any claim
    assert storage.saved == []


def test_a_storage_failure_releases_every_claim(client):
    http, service, storage = client
    storage.fail = True
    response = commit(http, [entry(description="A"), entry(description="B")])
    assert response.status_code == 502
    assert response.json()["code"] == "storage_write_failed"
    assert service.dedup.hashes == set()  # every row can be retried


def test_a_partial_failure_releases_only_the_rows_that_did_not_land(client):
    http, service, storage = client
    storage.fail_first = 1
    kept = entry(description="Bus")
    response = commit(http, [entry(description="Lunch"), kept])
    assert response.status_code == 201
    body = response.json()
    assert [result["status"] for result in body["results"]] == ["failed", "success"]
    assert body["results"][0]["error"] == "quota exceeded"
    assert body["summary"] == {"success": 1, "failed": 1, "duplicate": 0}
    assert service.dedup.hashes == {row_hash_for(kept)}  # the failed row stays importable
    assert len(storage.saved) == 1


def test_an_all_failed_chunk_releases_every_claim(client):
    http, service, storage = client
    storage.fail_first = 1
    response = commit(http, [entry()])
    assert response.status_code == 502
    assert service.dedup.hashes == set()
    assert storage.saved == []


def test_on_saved_runs_only_when_a_row_actually_landed(client):
    http, service, storage = client
    fired = []
    service.on_saved = lambda: fired.append(1)

    assert commit(http, [entry()]).status_code == 201
    assert fired == [1]

    again = commit(http, [entry()])  # already imported: nothing landed this time
    assert again.status_code == 201
    assert again.json()["summary"]["duplicate"] == 1
    assert fired == [1]

    storage.fail = True
    assert commit(http, [entry(description="Other")]).status_code == 502
    assert fired == [1]


# --- readiness and the cached records ------------------------------------------------------


def test_preview_returns_409_before_any_ai_call(client):
    http, service, _ = client

    def not_ready():
        raise StorageNotReadyError("needs_permission")

    app.dependency_overrides[get_storage_service] = not_ready
    response = preview(http, VALID_CSV)
    assert response.status_code == 409
    assert response.json() == {"code": "storage_not_ready", "status": "needs_permission"}
    assert service.mapping_strategy.suggest_calls == []
    assert service.mapping_strategy.classify_calls == []


async def test_a_saved_import_invalidates_the_cached_records():
    record_cache.clear()
    user = SimpleNamespace(id=7, default_currency="THB", default_payment_channel="Cash")
    service = get_import_service(
        mapping_strategy=FakeMapping(),
        dedup=FakeDedup(),
        defaults=EntryDefaults(user),
        current_user=user,
    )
    storage = CacheStorage()
    tag = ("google_sheets", "sheet-1")
    try:
        await record_cache.get_records(storage, 7, tag)  # a listing cached an empty sheet
        storage.records.append(ExpenseData(date=date(2025, 11, 5), amount=100, description="Lunch"))
        cached, _ = await record_cache.get_records(storage, 7, tag)
        assert cached == []  # still the copy from before the import

        service.on_saved()
        fresh, _ = await record_cache.get_records(storage, 7, tag)
        assert len(fresh) == 1  # refetched, so Insights sees the imported row
    finally:
        record_cache.clear()


# --- parser ------------------------------------------------------------------------------


def test_a_title_row_above_the_header_is_skipped():
    content = csv_text(
        ("My monthly budget",),
        (),
        ("Date", "Amount", "Description"),
        ("05/11/2025", "100", "Lunch"),
    )
    parsed = parse_file(content, "budget.csv", ImportMapping())
    assert parsed.header_row == 3  # line numbers stay the ones the user sees
    assert [header.name for header in parsed.headers] == ["Date", "Amount", "Description"]
    assert [row.number for row in parsed.rows] == [4]
    assert parsed.rows[0].cells == ["05/11/2025", "100", "Lunch"]


def test_a_byte_order_mark_does_not_reach_the_first_header():
    content = "Date,Amount,Description\n05/11/2025,100,Lunch".encode("utf-8-sig")
    parsed = parse_file(content, "bom.csv", ImportMapping())
    assert parsed.headers[0].name == "Date"
    assert field_for_header(parsed.headers[0].name) == "date"


def test_a_thai_windows_csv_reads():
    content = "วันที่,ราคา,รายละเอียด\n05/11/2025,100,อาหาร".encode("cp874")
    parsed = parse_file(content, "thai.csv", ImportMapping())
    assert [header.name for header in parsed.headers] == ["วันที่", "ราคา", "รายละเอียด"]
    assert parsed.rows[0].cells == ["05/11/2025", "100", "อาหาร"]


def test_a_semicolon_csv_is_sniffed():
    content = "Date;Amount;Description\n05/11/2025;100;Lunch".encode("utf-8")
    parsed = parse_file(content, "semi.csv", ImportMapping())
    assert len(parsed.headers) == 3
    assert parsed.rows[0].cells == ["05/11/2025", "100", "Lunch"]


def test_the_row_limit_counts_data_rows_only():
    header = ("Date", "Amount", "Description")
    body = [("05/11/2025", "100", f"Item {i}") for i in range(MAX_IMPORT_ROWS)]
    parsed = parse_file(csv_text(header, *body), "many.csv", ImportMapping())
    assert len(parsed.rows) == MAX_IMPORT_ROWS

    with pytest.raises(ImportTooManyRowsError) as excinfo:
        parse_file(
            csv_text(header, *body, ("05/11/2025", "100", "One too many")),
            "many.csv",
            ImportMapping(),
        )
    assert excinfo.value.max == MAX_IMPORT_ROWS


def test_columns_past_the_cap_are_ignored():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Date", "Amount", "Description"])
    sheet.append(["05/11/2025", "100", "Lunch"])
    sheet.cell(row=1, column=60, value="Note")
    sheet.cell(row=2, column=60, value="far right")
    buffer = io.BytesIO()
    workbook.save(buffer)

    parsed = parse_file(buffer.getvalue(), "wide.xlsx", ImportMapping())
    assert parsed.width == 3  # column 60 never read, so nothing past Description
    assert [header.name for header in parsed.headers] == ["Date", "Amount", "Description"]

    wide_csv = csv_text(("Date", "Amount", "Description") + ("",) * 56 + ("Note",),
                        ("05/11/2025", "100", "Lunch") + ("",) * 56 + ("far right",))
    assert parse_file(wide_csv, "wide.csv", ImportMapping()).width == 3
    assert MAX_COLUMNS == 50


def test_blank_lines_count_towards_the_scan_limit(client):
    http, service, _ = client
    content = b"Date,Amount\n" + b"\n" * MAX_SCANNED_ROWS + b"05/11/2025,100\n"
    response = preview(http, content)
    assert response.status_code == 413
    assert response.json() == {"code": "import_too_many_rows", "max": MAX_SCANNED_ROWS}
    assert service.mapping_strategy.suggest_calls == []


def test_an_xlsx_with_a_far_away_row_stops_at_the_scan_limit():
    workbook = Workbook()
    sheet = workbook.active
    sheet.append(["Date", "Amount", "Description"])
    sheet.cell(row=MAX_SCANNED_ROWS + 2, column=1, value="05/11/2025")
    buffer = io.BytesIO()
    workbook.save(buffer)
    with pytest.raises(ImportTooManyRowsError) as excinfo:
        parse_file(buffer.getvalue(), "gap.xlsx", ImportMapping())
    assert excinfo.value.max == MAX_SCANNED_ROWS


def test_preview_parses_the_file_off_the_event_loop(client, monkeypatch):
    import services.importer.import_service as import_service_module

    calls = []
    real_to_thread = import_service_module.asyncio.to_thread

    async def spy(func, *args, **kwargs):
        calls.append(func)
        return await real_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(import_service_module.asyncio, "to_thread", spy)
    http, _, _ = client
    response = preview(http, VALID_CSV)
    assert response.status_code == 200
    assert response.json()["summary"]["total"] == 2
    assert parse_file in calls


def test_extension_of_lowercases_the_upload_name():
    assert extension_of("Budget.XLSX") == ".xlsx"
    assert extension_of("no-extension") == ""


# --- mapping ------------------------------------------------------------------------------


def test_header_synonyms_span_english_burmese_and_thai():
    assert field_for_header("Transaction-Date") == "date"  # punctuation is normalized away
    assert field_for_header("  Notes ") == "description"
    assert field_for_header("Total amount") == "amount"
    assert field_for_header("ရက်စွဲ") == "date"
    assert field_for_header("ပမာဏ") == "amount"
    assert field_for_header("วันที่") == "date"
    assert field_for_header("ช่องทางชำระ") == "payment_channel"
    assert field_for_header("nonsense") is None
    assert field_for_header(None) is None


def test_user_column_overrides_win_and_a_null_blocks_the_synonyms():
    headers = [
        ImportHeader(index=0, name="Date"),
        ImportHeader(index=1, name="Amount"),
        ImportHeader(index=2, name="Notes"),
    ]
    columns, sources, missing = map_columns(headers, ImportMapping(columns={"date": 1}))
    assert columns == {"date": 1, "description": 2}
    assert sources["date"] == "user"
    assert sources["description"] == "synonym"
    assert sources["amount"] == "none"  # the user took the column "Amount" names
    assert missing == ["amount"]

    columns, sources, missing = map_columns(headers, ImportMapping(columns={"date": None}))
    assert columns == {"amount": 1, "description": 2}
    assert sources["date"] == "none"
    assert missing == []  # an explicit null means "don't map it", AI included


def test_a_column_index_past_the_end_of_the_file_is_invalid():
    with pytest.raises(ImportInvalidMappingError):
        map_columns([ImportHeader(index=0, name="Date")], ImportMapping(columns={"date": 5}))


def test_a_type_header_only_maps_when_its_values_look_like_types():
    plain = [ImportHeader(index=0, name="Type", samples=["Groceries", "Rent"])]
    columns, _, _ = map_columns(plain, ImportMapping())
    assert "type" not in columns

    typed = [ImportHeader(index=0, name="Type", samples=["expense", "income"])]
    columns, sources, _ = map_columns(typed, ImportMapping())
    assert columns["type"] == 0
    assert sources["type"] == "synonym"


def test_category_matching_prefers_user_override_then_exact_then_synonym():
    assert match_category("lunch budget", "expense", {"lunch budget": "Shopping"}) == "Shopping"
    assert match_category("FOOD", "expense", {}) == "Food"  # exact, case-insensitively
    assert match_category("lunch", "expense", {}) == "Food"  # synonym
    assert match_category("salary", "expense", {}) is None  # income-only: ask the AI
    assert match_category("salary", "income", {}) == "Salary"
    assert match_category("", "expense", {}) is None


def test_currency_signals_read_symbols_suffixes_and_words():
    assert detect_currency("฿1,200.50") == "THB"
    assert detect_currency("5000 Ks") == "MMK"
    assert detect_currency("$12.00") == "USD"
    assert detect_currency("1500 kyat") == "MMK"
    assert detect_currency("cookies") is None  # a bare "k" must sit on word boundaries


def test_type_words_span_three_languages():
    assert resolve_type("expense", {}) == "expense"
    assert resolve_type("รายจ่าย", {}) == "expense"
    assert resolve_type("ထွက်", {}) == "expense"
    assert resolve_type("income", {}) == "income"
    assert resolve_type("ဝင်", {}) == "income"
    assert resolve_type("รับ", {}) == "income"
    # The spec lists "ရာ" (expense) and "ရ" (income) separately, but Myanmar vowel
    # signs are combining marks, so normalize() folds them into one key and the
    # expense rule wins the tie. Pinned so changing it stays a deliberate choice.
    assert resolve_type("ရ", {}) == "expense"
    assert resolve_type("refund", {}) is None
    assert resolve_type("refund", {"refund": "income"}) == "income"  # the user's own word
    assert resolve_type("", {}) is None


# --- rows ----------------------------------------------------------------------------------


def test_date_order_comes_from_the_first_decisive_value():
    assert detect_date_order(["2025-11-05", "01/02/2025"]) == "YMD"
    assert detect_date_order(["25/12/2025"]) == "DMY"
    assert detect_date_order(["12/25/2025"]) == "MDY"
    assert detect_date_order(["05/11/2025"]) == "DMY"  # ambiguous: the TH/MM convention wins
    assert detect_date_order(["14 Nov 2025", "01/02/2025"]) == "DMY"  # a month name settles it
    assert detect_date_order([date(2025, 11, 5), "01/02/2025"]) == "DMY"  # native dates need none
    assert detect_date_order([]) == "DMY"


def test_amount_cells_become_signed_numbers_with_a_currency_signal():
    assert parse_amount("฿1,200.50") == (1200.5, "THB")
    assert parse_amount("5000 Ks") == (5000.0, "MMK")
    assert parse_amount("(120)") == (-120.0, None)
    assert parse_amount("-45.5") == (-45.5, None)
    assert parse_amount("free") == (None, None)
    assert parse_amount("0") == (None, None)  # zero is not an amount
    assert parse_amount(None) == (None, None)
    assert parse_amount(0) == (None, None)


def test_the_last_separator_with_one_or_two_digits_is_the_decimal():
    assert parse_amount("12,50") == (12.5, None)
    assert parse_amount("1.234,56") == (1234.56, None)
    assert parse_amount("1,234.56") == (1234.56, None)
    assert parse_amount("1 234,5") == (1234.5, None)
    assert parse_amount("1,234,567") == (1234567.0, None)  # a repeated separator is thousands
    assert parse_amount("1.234.567") == (1234567.0, None)
    assert parse_amount("5000 Ks.") == (5000.0, "MMK")  # the trailing dot is the currency's


def test_a_lone_separator_before_three_digits_follows_the_column():
    assert parse_amount("1,234") == (1234.0, None)  # no hint: thousands
    assert parse_amount("1,234", decimal=",") == (1.234, None)
    assert parse_amount("1.234", decimal=".") == (1.234, None)
    assert parse_amount("1.234", decimal=",") == (1234.0, None)
    assert column_decimal(["1,234", "12,50", "7,5"]) == ","
    assert column_decimal(["1,234", "1,234,567", "12.50"]) == "."
    assert column_decimal(["1,234", "12,50", "12.50"]) is None  # a tie decides nothing
    assert column_decimal(["1,234", 99.5, None]) is None


def test_only_an_outer_minus_or_parentheses_make_an_amount_negative():
    assert parse_amount("-50") == (-50.0, None)
    assert parse_amount("50-") == (-50.0, None)
    assert parse_amount("(50)") == (-50.0, None)
    assert parse_amount("-฿50") == (-50.0, "THB")
    assert parse_amount("100-200") == (None, None)
    assert parse_amount("(50") == (None, None)


def test_an_ambiguous_amount_follows_the_column_majority(client):
    http, _, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("05/11/2025", "1.234", "Rent"),
        ("05/11/2025", '"12,50"', "Lunch"),
        ("05/11/2025", '"7,5"', "Tea"),
    )
    rows = preview(http, content).json()["rows"]
    # The column writes decimals with a comma, so `1.234` is a thousand.
    assert [row["draft"]["amount"] for row in rows] == [1234.0, 12.5, 7.5]
    assert [row["status"] for row in rows] == ["valid"] * 3


def test_an_ambiguous_amount_with_no_majority_reads_as_thousands_with_a_warning(client):
    http, _, _ = client
    content = csv_text(
        ("Date", "Amount", "Description"),
        ("05/11/2025", '"1,234"', "Rent"),
        ("05/11/2025", "80", "Lunch"),
        ("05/11/2025", "100-200", "Range"),
    )
    rows = preview(http, content).json()["rows"]
    assert rows[0]["draft"]["amount"] == 1234.0
    assert rows[0]["status"] == "warning"
    assert rows[0]["issues"][0]["code"] == "amount_ambiguous"
    assert rows[1]["status"] == "valid"
    assert rows[2]["status"] == "error"
    assert rows[2]["issues"][0]["code"] == "amount_invalid"


# --- commit: the real DuplicateChecker (H6) -------------------------------------------
# Production wiring on SQLite with a real User row: FakeDedup can't expire ORM objects.

from models.users import User  # noqa: E402


async def wired_import_service(db):
    user = User(google_sub="g-h6-import", default_storage_provider="google_sheets")
    db.add(user)
    await db.commit()
    service = get_import_service(
        mapping_strategy=FakeMapping(),
        dedup=DuplicateChecker(db, user.id),
        defaults=EntryDefaults(user),
        current_user=user,
    )
    return service, user.id


def chunk():
    rows = [entry(description="Lunch"), entry(description="Taxi", category="Transportation"),
            entry(description="Coffee")]
    return rows, [ImportEntryCreate(**row) for row in rows], [row_hash_for(row) for row in rows]


async def test_real_dedup_commit_with_an_already_imported_row_saves_the_rest(db):
    service, user_id = await wired_import_service(db)
    _, entries, hashes = chunk()
    await DuplicateChecker(db, user_id).claim(hashes[1])  # imported by an earlier chunk
    record_cache._records[user_id] = record_cache._Entry(tag=("google_sheets", "s"), fetched_at=None, records=[])
    storage = ImportStorage()

    response = await service.commit(entries, storage)

    assert [item.status for item in response.results] == ["success", "duplicate", "success"]
    assert (response.summary.success, response.summary.duplicate) == (2, 1)
    assert len(storage.saved) == 2
    assert user_id not in record_cache._records  # on_saved ran
    assert await DuplicateChecker(db, user_id).exists_many(hashes) == set(hashes)


async def test_real_dedup_commit_write_failure_releases_only_this_chunks_claims(db):
    service, user_id = await wired_import_service(db)
    _, entries, hashes = chunk()
    await DuplicateChecker(db, user_id).claim(hashes[1])

    with pytest.raises(StorageWriteError):
        await service.commit(entries, ImportStorage(fail=True))

    assert await DuplicateChecker(db, user_id).exists_many(hashes) == {hashes[1]}


# --- a chunk whose write may have landed (503 storage_write_uncertain) ---------------------

from services.storage.errors import RecordNotFoundError, StorageWriteUncertainError  # noqa: E402


class UncertainOnceImportStorage(ImportStorage):
    """Keeps the ids it was sent (as Sheets does); the first write gets no clear answer."""

    def __init__(self, landed: bool):
        super().__init__()
        self.landed = landed
        self.failed_once = False

    async def insert_many(self, items):
        if not self.failed_once:
            self.failed_once = True
            if self.landed:
                self.saved.extend(items)
            raise StorageWriteUncertainError("ReadTimeout")
        self.saved.extend(items)
        return [BatchResult(filename="", status="success", data=item) for item in items]

    async def get_one(self, record_id):
        for record in self.saved:
            if record.id == record_id:
                return record
        raise RecordNotFoundError(record_id)


@pytest.mark.parametrize("landed, retried_status", [(True, "duplicate"), (False, "success")])
async def test_a_chunk_retried_after_an_uncertain_write_lands_once(db, landed, retried_status):
    service, user_id = await wired_import_service(db)
    _, entries, hashes = chunk()
    storage = UncertainOnceImportStorage(landed=landed)

    with pytest.raises(StorageWriteUncertainError):
        await service.commit(entries, storage)
    # The claims are kept (pending), and the preview doesn't call those rows duplicates.
    assert await DuplicateChecker(db, user_id).exists_many(hashes) == set()

    response = await service.commit(entries, storage)

    assert [item.status for item in response.results] == [retried_status] * 3
    assert len(storage.saved) == 3  # each row exactly once
    assert await DuplicateChecker(db, user_id).exists_many(hashes) == set(hashes)


class EveryRowUncertainOnceStorage(UncertainOnceImportStorage):
    """Notion's shape: no exception, but every item of the first chunk comes back write_uncertain."""

    async def insert_many(self, items):
        if not self.failed_once:
            self.failed_once = True
            if self.landed:
                self.saved.extend(items)
            return [BatchResult(filename="", status="failed", error=WRITE_UNCERTAIN, data=item)
                    for item in items]
        self.saved.extend(items)
        return [BatchResult(filename="", status="success", data=item) for item in items]

    async def find_by_entry_id(self, entry_id):
        for record in self.saved:
            if record.id == entry_id:
                return record
        return None


from services.storage.errors import WRITE_UNCERTAIN  # noqa: E402


@pytest.mark.parametrize("landed, retried_status", [(True, "duplicate"), (False, "success")])
async def test_a_chunk_whose_every_row_is_uncertain_keeps_its_claims(db, landed, retried_status):
    # Before S1 this raised a plain StorageWriteError and released every claim,
    # so a retried chunk could import rows that had already landed a second time.
    service, user_id = await wired_import_service(db)
    _, entries, hashes = chunk()
    storage = EveryRowUncertainOnceStorage(landed=landed)

    with pytest.raises(StorageWriteUncertainError):
        await service.commit(entries, storage)
    assert await DuplicateChecker(db, user_id).exists_many(hashes) == set()  # pending, not released

    response = await service.commit(entries, storage)

    assert [item.status for item in response.results] == [retried_status] * 3
    assert len(storage.saved) == 3  # each row exactly once
