import csv
import io
from typing import List

from openpyxl import Workbook

from schemas.expense import ExpenseData

# A cell starting with one of these is run as a formula by Excel/Sheets/LibreOffice.
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")

HEADERS = ["Date", "Type", "Amount", "Currency", "Category", "Description", "Payment channel", "Source"]


def _row(record: ExpenseData) -> list:
    # Amounts stay as entered, in their own currency: never converted.
    return [
        record.date.isoformat(),
        record.type,
        record.amount,
        record.currency,
        record.category,
        record.description,
        record.payment_channel or "",
        record.source or "",
    ]


def _csv_safe(value):
    """A leading `'` keeps user text like `=HYPERLINK(...)` from running as a formula.

    Only strings: amounts are floats, so a real negative amount stays a number.
    """
    if isinstance(value, str) and value.startswith(_FORMULA_PREFIXES):
        return "'" + value
    return value


def to_csv(records: List[ExpenseData]) -> bytes:
    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(HEADERS)
    writer.writerows([_csv_safe(value) for value in _row(record)] for record in records)
    # BOM so Excel reads the file as UTF-8 (Burmese and Thai descriptions).
    return buffer.getvalue().encode("utf-8-sig")


def to_xlsx(records: List[ExpenseData]) -> bytes:
    workbook = Workbook()
    sheet = workbook.active
    sheet.title = "Entries"
    sheet.append(HEADERS)
    for record in records:
        sheet.append(_row(record))
        # openpyxl stores any string starting with `=` as a formula; pin text
        # cells to the string type so they stay text, with no visible `'`.
        for cell in sheet[sheet.max_row]:
            if isinstance(cell.value, str):
                cell.data_type = "s"
    buffer = io.BytesIO()
    workbook.save(buffer)
    return buffer.getvalue()
