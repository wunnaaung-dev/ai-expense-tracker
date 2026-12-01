import csv
import io
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

from core.dependencies import get_storage_service
from core.security import get_current_user
from main import app
from schemas.expense import ExpenseData
from services.export.exporter import HEADERS
from tests.test_expense_schema import RecordingStorage

RECORDS = [
    ExpenseData(date=date(2026, 10, 22), amount=3500, description="မုန့်ဟင်းခါး", category="Food",
                type="expense", currency="MMK", payment_channel="Cash", source="voice"),
    ExpenseData(date=date(2026, 10, 1), amount=45000.5, description="Salary", category="Salary",
                type="income", currency="THB", payment_channel="Bank", source="manual"),
]


class ExportStorage(RecordingStorage):
    filters = []

    async def get_all(self, filters):
        self.filters.append(filters)
        return list(RECORDS)


@pytest.fixture
def client():
    ExportStorage.filters = []
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[get_storage_service] = ExportStorage
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_csv_export(client):
    response = client.get("/api/v1/export", params={"format": "csv"})
    assert response.status_code == 200
    assert response.headers["content-disposition"].startswith('attachment; filename="expense-tracker-')
    assert response.content.startswith(b"\xef\xbb\xbf")  # BOM for Excel
    rows = list(csv.reader(io.StringIO(response.content.decode("utf-8-sig"))))
    assert rows[0] == HEADERS
    assert rows[1] == ["2026-10-22", "expense", "3500.0", "MMK", "Food", "မုန့်ဟင်းခါး", "Cash", "voice"]
    assert rows[2][:4] == ["2026-10-01", "income", "45000.5", "THB"]


def test_xlsx_export(client):
    response = client.get("/api/v1/export", params={"format": "xlsx"})
    assert response.status_code == 200
    sheet = load_workbook(io.BytesIO(response.content)).active
    rows = list(sheet.iter_rows(values_only=True))
    assert list(rows[0]) == HEADERS
    assert rows[1][:6] == ("2026-10-22", "expense", 3500, "MMK", "Food", "မုန့်ဟင်းခါး")
    assert len(rows) == 3


def test_filters_are_passed_and_type_is_optional(client):
    client.get("/api/v1/export", params={"date_from": "2026-10-01", "date_to": "2026-10-31", "currency": "MMK"})
    client.get("/api/v1/export/count", params={"type": "income"})
    both, income = ExportStorage.filters
    assert (both.entry_type, both.currency, both.date_from, both.date_to) == (None, "MMK", date(2026, 10, 1), date(2026, 10, 31))
    assert income.entry_type == "income"


def test_count(client):
    assert client.get("/api/v1/export/count").json() == {"count": 2}


@pytest.mark.parametrize("params", [
    {"date_from": "2026-10-31", "date_to": "2026-10-01"},
    {"format": "pdf"},
    {"currency": "EUR"},
    {"type": "both"},
])
def test_bad_params_are_422(client, params):
    assert client.get("/api/v1/export", params=params).status_code == 422


# --- formula injection (M8) ------------------------------------------------------------

from services.export.exporter import to_csv, to_xlsx  # noqa: E402

HOSTILE = [
    "=HYPERLINK(\"http://evil.test\",\"click\")",
    "+1+1",
    "-2+3",
    "@SUM(A1:A2)",
    "\tTabbed",
    "\rReturn",
]


def hostile_records():
    records = [
        ExpenseData(date=date(2026, 10, 22), amount=50, description=text, category="Food",
                    type="expense", currency="THB", payment_channel="Cash", source="manual")
        for text in HOSTILE
    ]
    records.append(ExpenseData(date=date(2026, 10, 22), amount=-50.0, description="Refund",
                               category="Food", type="expense", currency="THB",
                               payment_channel="Cash", source="manual"))
    return records


def test_csv_prefixes_text_that_would_run_as_a_formula():
    rows = list(csv.reader(io.StringIO(to_csv(hostile_records()).decode("utf-8-sig"), newline="")))
    assert [row[5] for row in rows[1:len(HOSTILE) + 1]] == ["'" + text for text in HOSTILE]
    assert rows[-1][2] == "-50.0"  # a real negative amount is a number, never prefixed
    assert rows[-1][5] == "Refund"


def test_xlsx_keeps_formula_like_text_as_plain_text():
    sheet = load_workbook(io.BytesIO(to_xlsx(hostile_records()))).active
    for row_index, text in enumerate(HOSTILE, start=2):
        cell = sheet.cell(row=row_index, column=6)
        assert cell.data_type == "s"
        # No visible `'`. XML normalizes a stored `\r` to `\n` on the way back in.
        assert cell.value == text.replace("\r", "\n")
    amount = sheet.cell(row=len(HOSTILE) + 2, column=3)
    assert amount.value == -50
    assert amount.data_type == "n"
