"""Reading an uploaded .xlsx/.csv into clean rows.

Pure functions over the bytes the router already read into memory: nothing is
written to disk. `MAX_IMPORT_ROWS` is enforced while reading, so a huge sheet
stops at the limit instead of being fully parsed.

Row numbers are the 1-based line numbers the user sees in the spreadsheet, so
a preview's `header_row` / `row_number` can be sent back in the mapping and
still point at the same row.
"""
import csv
import io
import os
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any, List, Optional, Tuple

from openpyxl import load_workbook

from schemas.imports import ImportHeader, ImportMapping
from services.importer.errors import (
    ImportInvalidMappingError,
    ImportNoHeaderError,
    ImportParseError,
    ImportTooManyRowsError,
    ImportUnsupportedFormatError,
)
from services.importer.mapping import field_for_header

# Data rows after the header the file may contain (413 import_too_many_rows).
MAX_IMPORT_ROWS = 1000
# Lines read at all, empty ones included: a sheet padded with blank rows stops
# here instead of being walked to the end (413 import_too_many_rows too).
MAX_SCANNED_ROWS = 10_000
# Columns read per row; anything to the right is ignored.
MAX_COLUMNS = 50
# Header detection only scans this many non-empty rows.
HEADER_SCAN_ROWS = 10
# A synonym header needs at least this many matches to count as a header.
MIN_HEADER_MATCHES = 2
# Sample values kept per header column, for the AI mapper and the UI.
MAX_SAMPLES = 3
# Encodings tried in order: BOM-aware UTF-8, plain UTF-8, Thai Windows.
_ENCODINGS = ("utf-8-sig", "utf-8", "cp874")
# Delimiters the Sniffer may pick; a fixed list so it can't guess something odd.
_DELIMITERS = ",;\t|"


@dataclass
class SheetRow:
    """One non-empty spreadsheet line: its original number and cleaned cells."""

    number: int  # 1-based line number as the user sees it
    cells: List[Any]  # None marks an empty cell


@dataclass
class ParsedFile:
    """A parsed upload: the sheet list, the detected header and the data rows."""

    sheets: List[str]  # [] for csv
    sheet: Optional[str]  # None for csv
    header_row: int  # 1-based line number of the header
    headers: List[ImportHeader]
    rows: List[SheetRow]  # data rows after the header, empty rows dropped
    width: int  # column count with trailing empty columns trimmed


def extension_of(file_name: str) -> str:
    """Lowercased extension of an upload name, e.g. `.xlsx`."""
    return os.path.splitext(file_name or "")[1].lower()


def as_text(value: Any) -> str:
    """The display text of a cell: dates ISO, integral floats without `.0`."""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.isoformat(sep=" ", timespec="seconds")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def parse_file(data: bytes, file_name: str, mapping: ImportMapping) -> ParsedFile:
    """Read the upload, pick the header row and return the mapped sheet."""
    extension = extension_of(file_name)
    if extension == ".csv":
        sheets, sheet, rows = _read_csv(data, mapping)
    elif extension == ".xlsx":
        sheets, sheet, rows = _read_xlsx(data, mapping)
    else:
        raise ImportUnsupportedFormatError(extension)

    if not rows:
        raise ImportNoHeaderError()

    header_index, header_number = _select_header(rows, mapping)
    header_cells = rows[header_index].cells
    data_rows = rows[header_index + 1:]

    width = _width([header_cells] + [row.cells for row in data_rows])
    if width == 0:
        raise ImportNoHeaderError()

    headers = _build_headers(header_cells, data_rows, width)
    rows = [_fit(row, width) for row in data_rows]

    if len(rows) > MAX_IMPORT_ROWS:
        raise ImportTooManyRowsError(MAX_IMPORT_ROWS)
    return ParsedFile(sheets, sheet, header_number, headers, rows, width)


# --- readers ---------------------------------------------------------------------


def _read_csv(data: bytes, mapping: ImportMapping) -> Tuple[List[str], None, List[SheetRow]]:
    for encoding in _ENCODINGS:
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:
        raise ImportParseError("File is not readable as UTF-8 or Thai (cp874) text")

    try:
        delimiter = csv.Sniffer().sniff(text[:4096], delimiters=_DELIMITERS).delimiter
    except csv.Error:
        delimiter = ","
    try:
        lines: Any = csv.reader(io.StringIO(text), delimiter=delimiter)
        return [], None, _collect(lines, mapping)
    except csv.Error as exc:
        raise ImportParseError(f"File is not readable as CSV: {exc}") from exc


def _read_xlsx(data: bytes, mapping: ImportMapping) -> Tuple[List[str], str, List[SheetRow]]:
    try:
        workbook = load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    except Exception as exc:  # BadZipFile, InvalidFileException, ...
        raise ImportParseError(f"File is not a readable .xlsx: {exc}") from exc
    try:
        sheets = list(workbook.sheetnames)
        if not sheets:
            raise ImportParseError("The workbook has no sheets")
        if mapping.sheet is not None and mapping.sheet not in sheets:
            raise ImportInvalidMappingError(
                f"Sheet {mapping.sheet!r} is not in the file (has: {', '.join(sheets)})"
            )
        worksheet = workbook[mapping.sheet] if mapping.sheet else workbook.worksheets[0]
        # The stored dimension is the file's claim, not the data: a forged
        # A1:XFD1048576 would pad every row to 16384 cells. Read what is there.
        worksheet.reset_dimensions()
        rows = _collect(worksheet.iter_rows(values_only=True, max_col=MAX_COLUMNS), mapping)
        return sheets, worksheet.title, rows
    finally:
        workbook.close()


def _collect(lines: Any, mapping: ImportMapping) -> List[SheetRow]:
    """Clean rows as they stream in, stopping once the row limit is provably past.

    The header sits within the first 10 non-empty rows (auto) or at the given
    line (explicit), so once we hold `bound + MAX_IMPORT_ROWS` non-empty rows
    the data section alone must exceed the limit. Empty lines count towards
    `MAX_SCANNED_ROWS`, and only the first `MAX_COLUMNS` cells are kept.
    """
    bound = mapping.header_row if mapping.header_row is not None else HEADER_SCAN_ROWS
    rows: List[SheetRow] = []
    for number, values in enumerate(lines, start=1):
        if number > MAX_SCANNED_ROWS:
            raise ImportTooManyRowsError(MAX_SCANNED_ROWS)
        cells = [_clean(value) for value in values[:MAX_COLUMNS]]
        if not any(cell is not None for cell in cells):
            continue
        rows.append(SheetRow(number, cells))
        if len(rows) > bound + MAX_IMPORT_ROWS:
            raise ImportTooManyRowsError(MAX_IMPORT_ROWS)
    return rows


def _clean(value: Any) -> Any:
    """Trim whitespace from text; empty text becomes None (an empty cell)."""
    if isinstance(value, str):
        stripped = value.strip()
        return stripped or None
    return value


# --- header ----------------------------------------------------------------------


def _select_header(rows: List[SheetRow], mapping: ImportMapping) -> Tuple[int, int]:
    """(index, line number) of the header row: the user's choice, or detection."""
    if mapping.header_row is not None:
        for index, row in enumerate(rows):
            if row.number == mapping.header_row:
                return index, row.number
        raise ImportInvalidMappingError(f"Row {mapping.header_row} is not in the file")

    best: Optional[Tuple[Tuple[int, int], int]] = None
    for index, row in enumerate(rows[:HEADER_SCAN_ROWS]):
        matches = sum(1 for cell in row.cells if field_for_header(cell) is not None)
        if matches < MIN_HEADER_MATCHES:
            continue
        text_cells = sum(1 for cell in row.cells if isinstance(cell, str))
        score = (matches, text_cells)
        if best is None or score > best[0]:
            best = (score, index)
    if best is None:
        raise ImportNoHeaderError()
    return best[1], rows[best[1]].number


def _width(cell_lists: List[List[Any]]) -> int:
    """Column count of the widest kept row, trailing empty columns dropped."""
    return max(
        (index + 1 for cells in cell_lists for index, cell in enumerate(cells) if cell is not None),
        default=0,
    )


def _fit(row: SheetRow, width: int) -> SheetRow:
    return SheetRow(row.number, (row.cells[:width] + [None] * width)[:width])


def _build_headers(header_cells: List[Any], data_rows: List[SheetRow], width: int) -> List[ImportHeader]:
    """Header names (empty -> `Column N`, duplicates suffixed) plus 3 samples each."""
    headers: List[ImportHeader] = []
    seen: dict = {}
    for index in range(width):
        name = as_text(header_cells[index] if index < len(header_cells) else None)
        name = name or f"Column {index + 1}"
        count = seen.get(name, 0) + 1
        seen[name] = count
        if count > 1:
            name = f"{name} ({count})"
        samples = _samples(data_rows, index)
        headers.append(ImportHeader(index=index, name=name, samples=samples))
    return headers


def _samples(data_rows: List[SheetRow], index: int) -> List[str]:
    samples: List[str] = []
    for row in data_rows:
        text = as_text(row.cells[index] if index < len(row.cells) else None)
        if text:
            samples.append(text)
        if len(samples) == MAX_SAMPLES:
            break
    return samples
