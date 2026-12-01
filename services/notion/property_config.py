import logging
from typing import Any, Callable, Dict, Optional
from datetime import date
from constants.categories import DEFAULT_CATEGORY
from constants.currencies import CURRENCIES, DEFAULT_CURRENCY
from schemas.expense import ExpenseData
from services.notion.schema import FIELDS, NotionSchema, cell

logger = logging.getLogger(__name__)

TYPE_VALUES = ("expense", "income")

# Default name -> property schema, used only when we create properties (a new
# database, the backfill, repair). Reads and writes go by property id.
EXPENSE_DB_SCHEMA: Dict[str, Dict[str, Any]] = {
    "Name": {"title": {}},
    "Amount": {"number": {}},
    "Date": {"date": {}},
    "Category": {"select": {}},
    "Currency": {"select": {"options": [{"name": code} for code in CURRENCIES]}},
    "Type": {"select": {"options": [{"name": value} for value in TYPE_VALUES]}},
    "Sati ID": {"rich_text": {}},
}
# The schema to create each field's property with.
PROPERTY_SCHEMA_BY_FIELD: Dict[str, Dict[str, Any]] = {f.name: EXPENSE_DB_SCHEMA[f.default_name] for f in FIELDS}
# Optional fields that databases lacking them (older ones, or deleted by the user) get on their next write.
BACKFILL_FIELDS = ("category", "currency", "type", "entry_id")

# ExpenseData field -> how to encode its value as a Notion property value.
ENCODERS: Dict[str, Callable[[ExpenseData], Any]] = {
    "description": lambda item: {"title": [{"text": {"content": item.description}}]},
    "amount": lambda item: {"number": item.amount},
    "date": lambda item: {"date": {"start": item.date.isoformat()}},
    "category": lambda item: {"select": {"name": item.category}},
    "currency": lambda item: {"select": {"name": item.currency or DEFAULT_CURRENCY}},
    "type": lambda item: {"select": {"name": item.type}},
    "entry_id": lambda item: {"rich_text": [{"text": {"content": item.id}}] if item.id else []},
}


def build_properties(item: ExpenseData, schema: NotionSchema, fields=None) -> Dict[str, Any]:
    """The page payload, keyed by property id (Notion accepts ids, which survive renames).

    `fields` limits it to those fields (a PATCH sends only what changed); fields
    the database has no property for are left out.
    """
    return {
        schema.ids[name]: encode(item)
        for name, encode in ENCODERS.items()
        if (fields is None or name in fields) and name in schema.ids
    }


def _title_text(segments: Any) -> str:
    """Every title segment joined; mentions and equations carry plain_text but no `text`."""
    if not isinstance(segments, list):
        return ""
    return "".join(
        segment.get("plain_text") or (segment.get("text") or {}).get("content") or ""
        for segment in segments
        if isinstance(segment, dict)
    )


def _value(page: Dict[str, Any], schema: NotionSchema, field_name: str, key: str) -> Any:
    """A property's value; None when the property is missing, empty (Notion sends null) or another type."""
    return (cell(page, schema, field_name) or {}).get(key)


def _page_date(page: Dict[str, Any], schema: NotionSchema) -> Optional[date]:
    start = (_value(page, schema, "date", "date") or {}).get("start")
    if not isinstance(start, str):
        return None
    try:
        # The calendar day as the user entered it; a time ("2026-11-30T10:00:00.000+07:00") is dropped.
        return date.fromisoformat(start[:10])
    except ValueError:
        return None


def select_name(page: Dict[str, Any], schema: NotionSchema, field_name: str) -> Optional[str]:
    """The chosen option's name, or None when unset."""
    name = (_value(page, schema, field_name, "select") or {}).get("name")
    return name if isinstance(name, str) and name.strip() else None


def normalize_currency(raw: Optional[str]) -> Optional[str]:
    """THB for an unset value (pages from before currencies existed); None for an unknown one."""
    if raw is None:
        return DEFAULT_CURRENCY
    code = raw.strip().upper()
    return code if code in CURRENCIES else None


def normalize_type(raw: Optional[str]) -> Optional[str]:
    """expense for an unset value (pages from before income existed); None for an unknown one."""
    if raw is None:
        return "expense"
    value = raw.strip().lower()
    return value if value in TYPE_VALUES else None


def parse_notion_page(page: Dict[str, Any], schema: NotionSchema) -> Optional[ExpenseData]:
    """The page as a record, or None (logged) when a value can't be read.

    Unreadable means: no Date or Amount, or a Type/Currency option we don't know
    (option names match case-insensitively, so "Income" and "thb" still read).
    """
    expense_date = _page_date(page, schema)
    amount = _value(page, schema, "amount", "number")
    currency = normalize_currency(select_name(page, schema, "currency"))
    record_type = normalize_type(select_name(page, schema, "type"))
    unreadable = [
        name for name, ok in (
            ("Date", expense_date is not None),
            ("Amount", isinstance(amount, (int, float)) and not isinstance(amount, bool)),
            ("Currency", currency is not None),
            ("Type", record_type is not None),
        ) if not ok
    ]
    if unreadable:
        logger.warning("Skipping Notion page %s with unreadable %s", page.get("id"), "/".join(unreadable))
        return None

    return ExpenseData(
        date=expense_date,
        amount=amount,
        description=_title_text(_value(page, schema, "description", "title")),
        category=select_name(page, schema, "category") or DEFAULT_CATEGORY,
        # The page id is the record's id: it is how a single entry is addressed for update/delete.
        id=str(page["id"]) if page.get("id") else None,
        type=record_type,
        currency=currency,
    )
