"""Which Notion property holds which field, by the property's stable id.

Users may rename, reorder and add properties, so nothing here is addressed by
display name except a first guess: a database with no stored map yet (a new
one, or one connected before maps existed) is matched by the default names
below, then by type. From then on the stored id wins, whatever the property is
called — the Notion equivalent of the Sheets developer-metadata mapping.

Pure functions only; NotionStorageService fetches the properties and saves the map.
"""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

from constants.currencies import CURRENCIES

TITLE_ID = "title"  # Notion's id for a database's one title property, whatever it is called


@dataclass(frozen=True)
class NotionField:
    name: str           # ExpenseData field
    default_name: str   # the property name we create it with (and the first guess)
    type: str           # Notion property type
    required: bool      # reads and writes can't work without it


FIELDS: Tuple[NotionField, ...] = (
    NotionField("description", "Name", "title", True),
    NotionField("amount", "Amount", "number", True),
    NotionField("date", "Date", "date", True),
    NotionField("category", "Category", "select", False),
    NotionField("currency", "Currency", "select", False),
    NotionField("type", "Type", "select", False),
    # The entry id chosen before the write (the client's `client_id`, or one we
    # pick): how a retry finds out whether a write landed. Matched by name only,
    # never by type — any user text column could look like it.
    NotionField("entry_id", "Sati ID", "rich_text", False),
)
FIELDS_BY_NAME: Dict[str, NotionField] = {f.name: f for f in FIELDS}

# A select that holds only these options is that field, whatever it is called.
_OPTION_SIGNATURES = {
    "currency": {code.lower() for code in CURRENCIES},
    "type": {"expense", "income"},
}


@dataclass
class NotionSchema:
    ids: Dict[str, str]                                  # field -> property id
    names: Dict[str, str] = field(default_factory=dict)  # property id -> current name

    def id_of(self, field_name: str) -> Optional[str]:
        return self.ids.get(field_name)

    def name_of(self, field_name: str) -> Optional[str]:
        property_id = self.ids.get(field_name)
        return self.names.get(property_id) if property_id else None

    def as_map(self, target_id: str) -> Dict[str, Any]:
        """The shape stored in user_storage_config.schema_map."""
        return {"target_id": target_id, "fields": dict(self.ids)}


def stored_fields(schema_map: Optional[Dict[str, Any]], target_id: str) -> Dict[str, str]:
    """The stored field->id map, or {} when there is none or it belongs to another database."""
    if not isinstance(schema_map, dict) or _normalize(schema_map.get("target_id")) != _normalize(target_id):
        return {}
    fields = schema_map.get("fields")
    return {k: v for k, v in fields.items() if isinstance(v, str)} if isinstance(fields, dict) else {}


def _normalize(database_id: Any) -> str:
    return str(database_id or "").replace("-", "").lower()


def _options(prop: Dict[str, Any]) -> set:
    options = (prop.get("select") or {}).get("options") or []
    return {str(o.get("name", "")).lower() for o in options if isinstance(o, dict)}


def _guess(spec: NotionField, candidates: List[Tuple[str, Dict[str, Any]]]) -> Optional[str]:
    """The property id for a field with no stored id; None when nothing (or more than one) fits."""
    if spec.type == "title":
        return candidates[0][1].get("id") if candidates else None
    by_name = [p for name, p in candidates if name.strip().lower() == spec.default_name.lower()]
    if len(by_name) == 1:
        return by_name[0].get("id")
    signature = _OPTION_SIGNATURES.get(spec.name)
    if signature is not None:
        matching = [p for _, p in candidates if _options(p) and _options(p) <= signature]
        return matching[0].get("id") if len(matching) == 1 else None
    if spec.type in ("number", "date") and len(candidates) == 1:
        return candidates[0][1].get("id")
    return None  # e.g. two unnamed number columns: ambiguous, never a guess


def resolve(properties: Dict[str, Dict[str, Any]], stored: Dict[str, str]) -> Tuple[NotionSchema, List[str]]:
    """Map every field to a property id. Returns the schema and the required fields that are missing.

    `properties` is data_sources.retrieve()["properties"] (keyed by current name,
    each value carrying its stable "id" and "type"). A stored id is kept when the
    property still exists with the right type; when it is gone the field is
    missing — it is never re-guessed by name, which could pick a different
    column the user added.
    """
    by_id = {p.get("id"): (name, p) for name, p in properties.items() if isinstance(p, dict) and p.get("id")}
    ids: Dict[str, str] = {}
    taken: set = set()
    missing: List[str] = []

    for spec in FIELDS:
        property_id: Optional[str] = None
        if spec.name in stored:
            found = by_id.get(stored[spec.name])
            if found and found[1].get("type") == spec.type:
                property_id = stored[spec.name]
        else:
            candidates = [
                (name, p) for name, p in properties.items()
                if isinstance(p, dict) and p.get("type") == spec.type and p.get("id") not in taken
            ]
            property_id = _guess(spec, candidates)
        if property_id:
            ids[spec.name] = property_id
            taken.add(property_id)
        elif spec.required:
            missing.append(spec.name)

    names = {property_id: name for property_id, (name, _) in by_id.items()}
    return NotionSchema(ids=ids, names=names), missing


def free_name(default_name: str, properties: Dict[str, Any]) -> str:
    """A name for a property we create: the default, or suffixed when the user already uses it."""
    taken = {name.strip().lower() for name in properties}
    if default_name.lower() not in taken:
        return default_name
    candidate = f"{default_name} (Sati)"
    counter = 2
    while candidate.lower() in taken:
        candidate = f"{default_name} (Sati {counter})"
        counter += 1
    return candidate


def cell(page: Dict[str, Any], schema: NotionSchema, field_name: str) -> Optional[Dict[str, Any]]:
    """A page's value for a field, found by property id (page properties are keyed by name)."""
    property_id = schema.id_of(field_name)
    if property_id is None:
        return None
    for value in (page.get("properties") or {}).values():
        if isinstance(value, dict) and value.get("id") == property_id:
            return value
    return None
