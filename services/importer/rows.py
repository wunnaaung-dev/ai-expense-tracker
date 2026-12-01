"""Spreadsheet rows -> drafts, issues, occurrences and dedup hashes.

Two passes. `prepare_rows` (A) parses every cell that needs no AI and reports
the category values still unresolved, grouped by entry type in first-seen
order. The service then makes one batched `classify_categories` call per type,
and `build_rows` (B) finishes the categories, validates each draft with
`EntryCreate`, counts occurrences and hashes the rows. `apply_dedup` turns the
hash lookup into row statuses and `summarize` counts them.

Everything here is pure: no database, no AI, no storage — the hash lookup is
the service's job, so the rules stay testable on their own.
"""
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Dict, List, Optional, Tuple

from pydantic import ValidationError

from constants.categories import CATEGORIES_BY_TYPE, DEFAULT_CATEGORY
from schemas.expense import EntryCreate, EntryType
from schemas.imports import (
    DateOrder,
    ImportDraft,
    ImportField,
    ImportIssue,
    ImportMapping,
    ImportRow,
    ImportSummary,
    RowStatus,
    ValueField,
)
from services.dedup.hash_checker import DuplicateChecker
from services.importer.mapping import (
    detect_currency,
    match_category,
    normalize,
    resolve_channel,
    resolve_currency,
    resolve_type,
)
from services.importer.parser import ParsedFile, SheetRow, as_text

# Every field an ImportIssue can name (pydantic's `loc` for the row errors).
IMPORT_FIELDS = {"date", "amount", "description", "category", "type", "currency", "payment_channel"}
# Description limit, matching what the extraction prompts ask Gemini for.
MAX_DESCRIPTION = 500
# Excel's day-0: serial 1 is 1900-01-01 (with the 1900 leap-year bug folded in).
_EXCEL_EPOCH = datetime(1899, 12, 30)
# Excel serials that plausibly mean a date (20000 ≈ 1954, 80000 ≈ 2119).
_SERIAL_MIN, _SERIAL_MAX = 20000, 80000


@dataclass
class _Issue:
    """One problem on a row. `warning` rows still import; the rest don't."""

    code: str
    message: str
    field: Optional[ImportField] = None
    warning: bool = False

    def to_model(self) -> ImportIssue:
        return ImportIssue(field=self.field, code=self.code, message=self.message)


@dataclass
class RowContext:
    """Everything the per-row rules need, decided once per preview."""

    headers: list
    columns: Dict[ImportField, int]  # mapped fields only
    mapping: ImportMapping
    default_currency: str
    default_channel: str
    date_order: DateOrder
    today: date
    # The amount column's decimal separator by majority; settles `1,234` cells.
    amount_decimal: Optional[str] = None


@dataclass
class PreparedRow:
    """Pass A output: every cell parsed without AI, category may be pending."""

    row: SheetRow
    raw: Dict[str, str]  # header name -> cell text, as the file showed it
    date: Optional[date]
    amount: Optional[float]  # always positive once the sign rules applied
    currency: str
    description: str
    entry_type: Optional[EntryType]
    payment_channel: str
    category: str  # "" while `needs_ai` (pass B fills it in)
    category_raw: str  # the cell text pass B looks up in the AI result
    needs_ai: bool
    value_outcomes: Dict[Tuple[ValueField, str], str] = field(default_factory=dict)
    issues: List[_Issue] = field(default_factory=list)


@dataclass
class BuiltRow:
    """Pass B output: ready to be turned into an ImportRow once hashes are checked."""

    prepared: PreparedRow
    occurrence: int  # 0-based count of earlier identical rows in this file
    row_hash: Optional[str]  # None when the row can't be built
    draft: Optional[ImportDraft]
    issues: List[_Issue]


# --- pass A -----------------------------------------------------------------------


def prepare_rows(
    parsed: ParsedFile,
    mapping: ImportMapping,
    default_currency: str,
    default_channel: str,
    today: date,
) -> Tuple[List[PreparedRow], Dict[str, List[str]]]:
    """Parse every cell that needs no AI; report the categories still unresolved.

    Returns the prepared rows plus the unique unresolved category values per
    entry type, in first-seen order (the service caps how many go to the AI).
    """
    columns = {name: index for name, index in mapping.columns.items() if index is not None}
    amount_index = columns.get("amount")
    ctx = RowContext(
        headers=parsed.headers,
        columns=columns,
        mapping=mapping,
        default_currency=default_currency,
        default_channel=default_channel,
        date_order=mapping.date_order or "DMY",
        today=today,
        amount_decimal=None if amount_index is None else column_decimal(
            row.cells[amount_index] for row in parsed.rows if amount_index < len(row.cells)
        ),
    )
    prepared = [_prepare(ctx, row) for row in parsed.rows]
    return prepared, _unresolved_categories(prepared)


def _cell(ctx: RowContext, row: SheetRow, name: ImportField):
    index = ctx.columns.get(name)
    if index is None or index >= len(row.cells):
        return None
    return row.cells[index]


def _prepare(ctx: RowContext, row: SheetRow) -> PreparedRow:
    raw = {
        header.name: as_text(row.cells[index] if index < len(row.cells) else None)
        for index, header in enumerate(ctx.headers)
    }
    issues: List[_Issue] = []
    outcomes: Dict[Tuple[ValueField, str], str] = {}

    # date
    if "date" in ctx.columns:
        cell_date, issue = _date_cell(_cell(ctx, row, "date"), ctx.date_order, ctx.today)
        if issue is not None:
            issues.append(issue)
    else:
        cell_date = None
        issues.append(_Issue("column_missing", "No date column is mapped", "date"))

    # amount, still signed: `sign` mode reads the sign before it is normalized away
    if "amount" in ctx.columns:
        amount, signal, ambiguous = _read_amount(_cell(ctx, row, "amount"), ctx.amount_decimal)
        if amount is None:
            issues.append(_Issue("amount_invalid", "Amount is empty or not a number", "amount"))
        elif ambiguous:
            issues.append(
                _Issue("amount_ambiguous", "Read the separator as thousands; check the amount",
                       "amount", warning=True)
            )
    else:
        amount, signal = None, None
        issues.append(_Issue("column_missing", "No amount column is mapped", "amount"))

    entry_type = _entry_type(ctx, row, amount, issues)

    if amount is not None and amount < 0:
        amount = -amount
        if ctx.mapping.type_mode != "sign":
            issues.append(
                _Issue("amount_negative_abs", "Negative amount stored as its absolute value",
                       "amount", warning=True)
            )

    # currency: column override -> column signal -> amount-cell signal -> default
    column_raw = as_text(_cell(ctx, row, "currency")) if "currency" in ctx.columns else None
    currency = resolve_currency(
        column_raw, signal, ctx.mapping.value_maps.get("currency", {}), ctx.default_currency
    )
    if column_raw:
        outcomes[("currency", normalize(column_raw))] = currency

    channel = _channel(ctx, row, issues, outcomes)
    category, category_raw, needs_ai = _category(ctx, row, entry_type, outcomes)

    description = as_text(_cell(ctx, row, "description")) if "description" in ctx.columns else ""

    return PreparedRow(
        row=row,
        raw=raw,
        date=cell_date,
        amount=amount,
        currency=currency,
        description=description[:MAX_DESCRIPTION],
        entry_type=entry_type,
        payment_channel=channel,
        category=category,
        category_raw=category_raw,
        needs_ai=needs_ai,
        value_outcomes=outcomes,
        issues=issues,
    )


def _entry_type(ctx: RowContext, row: SheetRow, amount: Optional[float],
                issues: List[_Issue]) -> Optional[EntryType]:
    mode = ctx.mapping.type_mode
    if mode == "fixed":
        return ctx.mapping.fixed_type
    if mode == "sign":
        # The amount decides; a row with no amount already has its own error.
        return None if amount is None else ("expense" if amount < 0 else "income")
    if "type" not in ctx.columns:
        issues.append(_Issue("column_missing", "No type column is mapped", "type"))
        return None
    text = as_text(_cell(ctx, row, "type"))
    resolved = resolve_type(text, ctx.mapping.value_maps.get("type", {}))
    if resolved is None:
        issues.append(_Issue("type_unrecognized", f"Type {text!r} is not expense/income", "type"))
    return resolved


def _channel(ctx: RowContext, row: SheetRow, issues: List[_Issue],
             outcomes: Dict[Tuple[ValueField, str], str]) -> str:
    if "payment_channel" not in ctx.columns:
        return ctx.default_channel  # no column: the user's default, no warning
    text = as_text(_cell(ctx, row, "payment_channel"))
    if not text:
        return ctx.default_channel  # empty cell: the default, no warning
    resolved = resolve_channel(text, ctx.mapping.value_maps.get("payment_channel", {}))
    if resolved is None:
        issues.append(
            _Issue("channel_unrecognized", f"Payment channel {text!r} is not Cash or Bank",
                   "payment_channel", warning=True)
        )
        resolved = ctx.default_channel
    outcomes[("payment_channel", normalize(text))] = resolved
    return resolved


def _category(ctx: RowContext, row: SheetRow, entry_type: Optional[EntryType],
              outcomes: Dict[Tuple[ValueField, str], str]) -> Tuple[str, str, bool]:
    """(category, raw cell text, needs the AI). An empty cell defaults quietly."""
    if "category" not in ctx.columns:
        return DEFAULT_CATEGORY, "", False
    raw = as_text(_cell(ctx, row, "category"))
    if not raw:
        return DEFAULT_CATEGORY, "", False
    # A row whose type failed falls back to the expense list for the lookup;
    # it never reaches a draft anyway.
    match = match_category(raw, entry_type or "expense", ctx.mapping.value_maps.get("category", {}))
    if match is None:
        return "", raw, True
    outcomes[("category", normalize(raw))] = match
    return match, raw, False


def _unresolved_categories(prepared: List[PreparedRow]) -> Dict[str, List[str]]:
    unresolved: Dict[str, List[str]] = {}
    seen: set = set()
    for item in prepared:
        if not item.needs_ai:
            continue
        key = (item.entry_type or "expense", normalize(item.category_raw))
        if key in seen:
            continue
        seen.add(key)
        unresolved.setdefault(key[0], []).append(item.category_raw)
    return unresolved


# --- pass B -----------------------------------------------------------------------


def build_rows(prepared: List[PreparedRow], ai_maps: Dict[str, Dict[str, str]],
               mapping: ImportMapping) -> List[BuiltRow]:
    """Finish the categories, validate drafts, count occurrences and hash rows.

    `ai_maps` is keyed by entry type and then by normalized raw value — exactly
    what `ColumnMappingStrategy.classify_categories` returns after the service
    normalizes it. A value the AI didn't cover lands on General with a warning.
    """
    built: List[BuiltRow] = []
    seen: Dict[tuple, int] = {}
    for item in prepared:
        issues = list(item.issues)
        category = item.category
        if item.needs_ai:
            category = _ai_category(item, ai_maps, issues)
            # The effective map is completed here, when the value is finally known.
            item.value_outcomes[("category", normalize(item.category_raw))] = category
        draft = _draft(item, category, issues)

        occurrence, row_hash = 0, None
        if draft is not None:
            key = (
                draft.type,
                draft.date,
                draft.amount,
                draft.currency,
                " ".join(draft.description.lower().split()),
            )
            occurrence = seen.get(key, 0)
            seen[key] = occurrence + 1
            row_hash = DuplicateChecker.compute_row_hash(draft, occurrence)
        built.append(BuiltRow(item, occurrence, row_hash, draft, issues))
    return built


def _ai_category(item: PreparedRow, ai_maps: Dict[str, Dict[str, str]],
                 issues: List[_Issue]) -> str:
    type_key = item.entry_type or "expense"
    candidate = ai_maps.get(type_key, {}).get(normalize(item.category_raw))
    if candidate in CATEGORIES_BY_TYPE[type_key]:
        return candidate
    issues.append(
        _Issue("category_defaulted", f"No category found for {item.category_raw!r}; using General",
               "category", warning=True)
    )
    return DEFAULT_CATEGORY


def _draft(item: PreparedRow, category: str, issues: List[_Issue]) -> Optional[ImportDraft]:
    """Validate through EntryCreate so the per-type and decimal rules apply.

    A validation failure is an issue on this row, never a 422 for the request.
    """
    if item.date is None or item.amount is None or item.entry_type is None:
        return None  # an error issue already says why
    try:
        entry = EntryCreate(
            type=item.entry_type,
            amount=item.amount,
            currency=item.currency,
            date=item.date,
            category=category,
            description=item.description,
            payment_channel=item.payment_channel,
            source="import",
        )
    except ValidationError as exc:
        first = exc.errors()[0]
        loc = first.get("loc") or ()
        field_name = loc[0] if loc and loc[0] in IMPORT_FIELDS else None
        issues.append(_Issue("entry_invalid", str(first.get("msg", "invalid entry")), field_name))
        return None
    return ImportDraft(
        type=entry.type,
        amount=entry.amount,
        currency=entry.currency,
        date=entry.date,
        category=entry.category,
        description=entry.description,
        payment_channel=entry.payment_channel,
        source="import",
    )


# --- status -----------------------------------------------------------------------


def apply_dedup(built: List[BuiltRow], existing: set) -> List[ImportRow]:
    """Attach statuses now that the hash lookup (one batched query) is back."""
    return [
        ImportRow(
            row_number=item.prepared.row.number,
            status=status_of(item.row_hash, item.issues, existing),
            occurrence=item.occurrence,
            draft=item.draft,
            issues=[issue.to_model() for issue in item.issues],
            raw=item.prepared.raw,
        )
        for item in built
    ]


def status_of(row_hash: Optional[str], issues: List[_Issue], existing: set) -> RowStatus:
    """error > duplicate > warning > valid (section 6)."""
    if any(not issue.warning for issue in issues):
        return "error"
    if row_hash and row_hash in existing:
        return "duplicate"
    if any(issue.warning for issue in issues):
        return "warning"
    return "valid"


def summarize(rows: List[ImportRow]) -> ImportSummary:
    summary = ImportSummary(total=len(rows))
    for row in rows:
        setattr(summary, row.status, getattr(summary, row.status) + 1)
    return summary


# --- dates -------------------------------------------------------------------------


_MONTHS = {
    "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
    "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
    "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9, "oct": 10,
    "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
}
_DAY_FIRST = re.compile(r"^(\d{1,2})\s+([A-Za-z]+),?\s+(\d{2,4})$")  # 14 Nov 2026
_MONTH_FIRST = re.compile(r"^([A-Za-z]+)\s+(\d{1,2}),?\s+(\d{2,4})$")  # Nov 14, 2026
_PARTS = re.compile(r"[/\-.]")


def detect_date_order(values) -> DateOrder:
    """The column's day order from its first decisive value: YMD if the first
    part is 4 digits, DMY if the first part > 12, MDY if the second is > 12,
    otherwise DMY (the common order in TH/MM)."""
    for value in values:
        if not isinstance(value, str):
            continue  # native dates and serials need no order
        text = value.strip()
        if _DAY_FIRST.match(text) or _MONTH_FIRST.match(text):
            continue  # a month name settles it already
        parts = [part.strip() for part in _PARTS.split(text)]
        if len(parts) != 3 or not all(part.isdigit() for part in parts):
            continue
        if len(parts[0]) == 4:
            return "YMD"
        if int(parts[0]) > 12:
            return "DMY"
        if int(parts[1]) > 12:
            return "MDY"
    return "DMY"


def _date_cell(value, order: DateOrder, today: date) -> Tuple[Optional[date], Optional[_Issue]]:
    parsed = _read_date(value, order, today)
    if parsed is None:
        text = "empty cell" if value in (None, "") else f"{as_text(value)!r}"
        return None, _Issue("date_invalid", f"Cannot read {text} as a date", "date")
    if parsed > today + timedelta(days=1):
        return parsed, _Issue("date_in_future", f"{parsed.isoformat()} is in the future", "date",
                             warning=True)
    return parsed, None


def _read_date(value, order: DateOrder, today: date) -> Optional[date]:
    if value is None or (isinstance(value, str) and not value.strip()):
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return _from_serial(float(value)) if _SERIAL_MIN <= value <= _SERIAL_MAX else None

    text = str(value).strip()
    if text.isdigit() and _SERIAL_MIN <= int(text) <= _SERIAL_MAX:
        return _from_serial(float(text))
    return _text_date(text, order, today)


def _text_date(text: str, order: DateOrder, today: date) -> Optional[date]:
    match = _DAY_FIRST.match(text)
    if match:
        day, month_name, year = match.groups()
        month = _MONTHS.get(month_name.lower())
        if month:
            return _build(int(year), month, int(day), today)
    match = _MONTH_FIRST.match(text)
    if match:
        month_name, day, year = match.groups()
        month = _MONTHS.get(month_name.lower())
        if month:
            return _build(int(year), month, int(day), today)

    parts = [part.strip() for part in _PARTS.split(text)]
    if len(parts) != 3 or not all(part.isdigit() for part in parts):
        return None
    if order == "DMY":
        day, month, year = parts
    elif order == "MDY":
        month, day, year = parts
    else:
        year, month, day = parts
    return _build(int(year), int(month), int(day), today)


def _build(year: int, month: int, day: int, today: date) -> Optional[date]:
    year = _fix_year(year, today)
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _fix_year(year: int, today: date) -> int:
    """Buddhist Era and 2-digit years, in that order.

    A 2-digit year reads as 20xx; when that lands more than a year in the
    future, the Buddhist reading (yy + 2500 - 543) is tried instead, so
    `14/11/2569` and `69` both land on 2026.
    """
    if year > 2400:
        return year - 543
    if year < 100:
        candidate = 2000 + year
        if candidate > today.year + 1:
            buddhist = year + 1957  # yy + 2500 - 543
            if buddhist <= today.year + 1:
                return buddhist
        return candidate
    return year


def _from_serial(days: float) -> date:
    return (_EXCEL_EPOCH + timedelta(days=days)).date()


# --- amounts ----------------------------------------------------------------------


_AMOUNT_JUNK = re.compile(r"[^\d.,()\-]")
_AMOUNT_BODY = re.compile(r"^[\d.,]*\d[\d.,]*$")


def parse_amount(value, decimal: Optional[str] = None) -> Tuple[Optional[float], Optional[str]]:
    """(signed amount, currency signal found in the text), None when unusable.

    0, empty and unparseable all return None: the caller turns that into an
    `amount_invalid` error. Parentheses or a leading/trailing minus make it
    negative; the sign rules (type_mode) run after this. `decimal` settles an
    ambiguous `1,234` (see `_read_amount`).
    """
    amount, signal, _ = _read_amount(value, decimal)
    return amount, signal


def _read_amount(value, decimal: Optional[str]) -> Tuple[Optional[float], Optional[str], bool]:
    """parse_amount plus whether the separator was a guess.

    The decimal separator is the last `,`/`.` when 1–2 digits follow it; when
    both appear, the last one is the decimal. One separator followed by exactly
    3 digits (`1,234`, `1.234`) is ambiguous: `decimal` (the column majority)
    decides, else it reads as thousands and the third value is True.
    """
    if value is None or isinstance(value, bool):
        return None, None, False
    if isinstance(value, (int, float)):
        amount = float(value)
        return (amount if amount else None), None, False

    text = str(value).strip()
    if not text:
        return None, None, False
    signal = detect_currency(text)
    # Currency words, symbols and spaces go; separators, the sign and parentheses stay.
    core = _AMOUNT_JUNK.sub("", text).rstrip(".,")
    negative = False
    if core.startswith("(") and core.endswith(")"):
        negative, core = True, core[1:-1]
    if core.startswith("-"):
        negative, core = True, core[1:]
    elif core.endswith("-"):
        negative, core = True, core[:-1]
    if not _AMOUNT_BODY.match(core):
        return None, signal, False  # a minus or parenthesis inside: `100-200`

    separator, ambiguous = _decimal_separator(core)
    if ambiguous and decimal is not None:
        # The column decides: its decimal stays one, the other char is thousands.
        separator, ambiguous = (separator if separator == decimal else None), False
    elif ambiguous:
        separator = None  # no majority: thousands, flagged
    if separator is None:
        number = core.replace(",", "").replace(".", "")
    else:
        whole, _, fraction = core.rpartition(separator)
        number = whole.replace(",", "").replace(".", "") + "." + fraction
    try:
        amount = float(number)
    except ValueError:
        return None, signal, False
    if not amount:
        return None, signal, False
    return (-amount if negative else amount), signal, ambiguous


def _decimal_separator(core: str) -> Tuple[Optional[str], bool]:
    """(the decimal separator or None, ambiguous) for digits and `,`/`.` only."""
    last = max(core.rfind(","), core.rfind("."))
    if last < 0:
        return None, False
    char = core[last]
    if "," in core and "." in core:
        return char, False
    if core.count(char) > 1:
        return None, False  # 1,234,567: repeated, so thousands
    if len(core) - last - 1 == 3:
        return char, True  # 1,234 or 1.234
    return char, False


def amount_decimal_hint(value) -> Optional[str]:
    """Which character this cell proves is the decimal separator, if any.

    Only unambiguous cells count: `12,50` says `,`, and `1,234,567` says `.`
    (a repeated separator is the thousands one).
    """
    if not isinstance(value, str):
        return None
    core = _AMOUNT_JUNK.sub("", value).strip("()-").rstrip(".,")
    separator, ambiguous = _decimal_separator(core)
    if ambiguous:
        return None
    if separator is not None:
        return separator
    for char, other in ((",", "."), (".", ",")):
        if core.count(char) > 1:
            return other
    return None


def column_decimal(values) -> Optional[str]:
    """The decimal separator most of a column's unambiguous cells use; None on a tie."""
    counts = {",": 0, ".": 0}
    for value in values:
        hint = amount_decimal_hint(value)
        if hint:
            counts[hint] += 1
    if counts[","] == counts["."]:
        return None
    return "," if counts[","] > counts["."] else "."
