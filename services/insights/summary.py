"""Per-currency income/expense/net totals for one date range (the Insights donut).

Rows reach this module in whatever form the backend holds them: raw Sheets
cells, raw Notion properties, or an already parsed ExpenseData. Every parse
here is therefore tolerant — a row that can't be read is skipped and logged
instead of failing the whole read — and totals are kept as integer minor units
per currency so sums never drift and currencies are never added together.
"""
import logging
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from typing import Any, Dict, Iterable, List, Optional

from constants.currencies import CURRENCIES, DEFAULT_CURRENCY
from core import clock
from schemas.expense import Currency
from schemas.insights import CurrencySummary, SummaryPeriod, SummaryResponse
# Sheets counts dates as days since 1899-12-30; the codec owns that epoch.
from services.google_sheets.codec import SHEETS_EPOCH

logger = logging.getLogger(__name__)

_INCOME = "income"
_EXPENSE = "expense"


@dataclass(frozen=True)
class SummaryRow:
    """One record reduced to the five fields the summary reads.

    Values stay raw on purpose: `date` may be a date, an aware datetime, a
    Sheets serial number or an ISO string; `amount`, `entry_type` and
    `currency` are whatever the cell/property holds (None included).
    """
    id: Optional[str]
    date: Any
    entry_type: Any
    amount: Any
    currency: Any


@dataclass
class CurrencyTotals:
    """One currency's totals in integer minor units (THB/USD cents, MMK whole)."""
    income_units: int = 0
    expense_units: int = 0
    income_count: int = 0
    expense_count: int = 0

    @property
    def count(self) -> int:
        return self.income_count + self.expense_count


@dataclass
class SummaryTotals:
    """What one read of a range produced: totals per currency and what was skipped."""
    currencies: Dict[str, CurrencyTotals] = field(default_factory=dict)
    # Rows storage returned that couldn't be read at all.
    skipped: int = 0


def _decimals(currency: str) -> int:
    """Digits kept for `currency`: MMK is whole, THB/USD have cents."""
    return 0 if currency == "MMK" else 2


def _row_date(value: Any) -> date:
    """The calendar day a value means, in Bangkok time.

    ISO datetimes are converted before the day is taken (a timestamp just after
    midnight UTC is already the next day in Bangkok); Sheets serial numbers
    count days since 1899-12-30. Anything unparseable raises ValueError.
    """
    if isinstance(value, datetime):
        return value.astimezone(clock.BANGKOK).date() if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)):
        return SHEETS_EPOCH + timedelta(days=int(value))
    text = str(value).strip()
    if text == "":
        raise ValueError("no date")
    try:
        return date.fromisoformat(text)
    except ValueError:
        pass
    parsed = datetime.fromisoformat(text)  # e.g. "2026-11-05T17:30:00Z"
    return parsed.astimezone(clock.BANGKOK).date() if parsed.tzinfo else parsed.date()


def _row_type(value: Any) -> str:
    """`income`/`expense` from whatever the value holds; a blank cell is an expense."""
    text = "" if value is None else str(value).strip().lower()
    if text == "":
        return _EXPENSE
    if text in (_EXPENSE, _INCOME):
        return text
    raise ValueError(f"unknown type {value!r}")


def _row_amount(value: Any) -> Decimal:
    """The amount as a Decimal; commas and text-free numbers are tolerated."""
    if value is None:
        raise ValueError("no amount")
    if isinstance(value, str):
        value = value.replace(",", "").strip()
        if value == "":
            raise ValueError("no amount")
    try:
        return Decimal(str(value))
    except InvalidOperation as exc:
        raise ValueError(f"unreadable amount {value!r}") from exc


def _row_currency(value: Any) -> str:
    """The currency code; a blank value is THB (records from before currencies existed)."""
    text = "" if value is None else str(value).strip()
    if text == "":
        return DEFAULT_CURRENCY
    if text in CURRENCIES:
        return text
    raise ValueError(f"unknown currency {value!r}")


def _minor_units(amount: Decimal, currency: str) -> int:
    """The amount in integer minor units, rounded half away from zero."""
    scaled = amount * (Decimal(10) ** _decimals(currency))
    return int(scaled.quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def reduce_summary(rows: Iterable[SummaryRow], date_from: date, date_to: date) -> SummaryTotals:
    """Sum `rows` into per-currency totals over [date_from, date_to], both ends inclusive.

    Unreadable rows are skipped and logged at DEBUG with their id; rows outside
    the range are simply not counted (Sheets has to read every row to find them).
    """
    totals = SummaryTotals()
    for row in rows:
        if all(_blank(getattr(row, name)) for name in ("id", "date", "entry_type", "amount", "currency")):
            continue  # an empty row between records (or one holding only user columns)
        try:
            day = _row_date(row.date)
            if not date_from <= day <= date_to:
                continue
            entry_type = _row_type(row.entry_type)
            amount = _row_amount(row.amount)
            currency = _row_currency(row.currency)
        except ValueError as exc:
            totals.skipped += 1
            logger.debug("summary: skipped row id=%s: %s", row.id, exc)
            continue
        if entry_type == _EXPENSE:
            amount = abs(amount)  # a refund/credit in the expense column counts the other way
        units = _minor_units(amount, currency)
        bucket = totals.currencies.setdefault(currency, CurrencyTotals())
        if entry_type == _INCOME:
            bucket.income_units += units
            bucket.income_count += 1
        else:
            bucket.expense_units += units
            bucket.expense_count += 1
    return totals


def format_units(units: int, currency: str) -> str:
    """Integer minor units -> the money string the response carries (2 dp, MMK 0 dp)."""
    decimals = _decimals(currency)
    value = Decimal(units) / (Decimal(10) ** decimals)
    return f"{value:.{decimals}f}"


def pick_default_currency(totals: Dict[str, CurrencyTotals], user_default: str) -> str:
    """The currency the donut opens on: the user's when the range has entries in it,
    else the busiest currency (CURRENCIES order breaks ties), else the user's."""
    if user_default in totals:
        return user_default
    present = [code for code in CURRENCIES if code in totals]
    if not present:
        return user_default
    return max(present, key=lambda code: totals[code].count)


def build_summary(
    totals: SummaryTotals,
    date_from: date,
    date_to: date,
    user_default: str,
    currency: Optional[str],
    generated_at: datetime,
) -> SummaryResponse:
    """The response: one entry per currency in CURRENCIES order, money as strings.

    `currency` narrows it to that one currency — zeroed when the range holds no
    records in it — and becomes the defaultCurrency; without it every currency
    with records is listed and the default follows `pick_default_currency`.
    """
    if currency is not None:
        codes: List[str] = [currency]
        default_currency: str = currency
    else:
        codes = [code for code in CURRENCIES if code in totals.currencies]
        default_currency = pick_default_currency(totals.currencies, user_default)

    currencies = []
    for code in codes:
        sums = totals.currencies.get(code, CurrencyTotals())
        currencies.append(CurrencySummary(
            currency=code,
            income=format_units(sums.income_units, code),
            expense=format_units(sums.expense_units, code),
            net=format_units(sums.income_units - sums.expense_units, code),
            income_count=sums.income_count,
            expense_count=sums.expense_count,
        ))
    return SummaryResponse(
        period=SummaryPeriod(date_from=date_from, date_to=date_to),
        currencies=currencies,
        default_currency=default_currency,
        generated_at=generated_at,
        skipped=totals.skipped,
    )
