"""Notion data sources and pages for tests, with property ids the way the API sends them.

Pages are keyed by property name but every value carries the property's stable
"id"; the storage reads and writes by that id (H2), so fixtures must have it.
"""
from typing import Any, Dict, Optional

from services.notion.schema import FIELDS, NotionSchema

# field -> property id. "title" is what Notion uses for the title property.
FIELD_IDS = {"description": "title", "amount": "a1", "date": "d1", "category": "c1", "currency": "c2", "type": "t1", "entry_id": "e1"}
DEFAULT_NAMES = {f.name: f.default_name for f in FIELDS}
TYPES = {f.name: f.type for f in FIELDS}
ID_BY_DEFAULT_NAME = {DEFAULT_NAMES[name]: property_id for name, property_id in FIELD_IDS.items()}


def ds_properties(*fields: str, names: Optional[Dict[str, str]] = None) -> Dict[str, Dict[str, Any]]:
    """data_sources.retrieve()["properties"]: every field by default, `names` renames some."""
    names = names or {}
    return {
        names.get(name, DEFAULT_NAMES[name]): {"id": FIELD_IDS[name], "type": TYPES[name]}
        for name in (fields or FIELD_IDS)
    }


def schema(*fields: str) -> NotionSchema:
    """The schema the storage resolves for ds_properties(*fields)."""
    fields = fields or tuple(FIELD_IDS)
    return NotionSchema(
        ids={name: FIELD_IDS[name] for name in fields},
        names={FIELD_IDS[name]: DEFAULT_NAMES[name] for name in fields},
    )


def with_ids(properties: Dict[str, Dict[str, Any]], names: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Name-keyed page values (default names) with their ids added; `names` renames them."""
    renamed = {DEFAULT_NAMES[field]: new for field, new in (names or {}).items()}
    return {
        renamed.get(name, name): {**value, "id": ID_BY_DEFAULT_NAME[name]}
        for name, value in properties.items()
    }


def add_properties(properties: Dict[str, Dict[str, Any]], created: Dict[str, Dict[str, Any]]) -> None:
    """What data_sources.update does to the schema: each new property gets an id and its type."""
    for name, definition in created.items():
        properties[name] = {"id": f"new-{name}", "type": next(iter(definition))}


def update_page(page_properties: Dict[str, Any], sent: Dict[str, Any]) -> None:
    """What pages.update does: values sent keyed by id replace the property with that id."""
    by_id = {value.get("id"): name for name, value in page_properties.items()}
    for property_id, value in sent.items():
        name = by_id.get(property_id, property_id)
        page_properties[name] = {**value, "id": property_id}

