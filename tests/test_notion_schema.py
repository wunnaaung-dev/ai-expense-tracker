"""Notion properties are addressed by their stable id, so users may rename and add them (H2)."""
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.crypto import encrypt_credentials
from core.dependencies import build_notion_storage, get_repairable_storage, get_storage_config_service
from core.security import get_current_user
from main import app
from models.storage import UserStorageConfig
from models.users import User
from schemas.expense import EntryFilter, ExpenseData
from services.notion.schema import resolve, stored_fields
from services.storage.errors import StorageSchemaBrokenError
from tests.notion_fixtures import FIELD_IDS, add_properties, ds_properties, update_page, with_ids

DB = "0123456789abcdef0123456789abcdef"


# --- resolving the map (pure) ------------------------------------------------------------

def test_no_map_resolves_by_default_name():
    schema, missing = resolve(ds_properties(), {})
    assert schema.ids == FIELD_IDS and missing == []


def test_a_stored_id_wins_whatever_the_property_is_called():
    renamed = ds_properties(names={"amount": "Price", "date": "When", "type": "Kind"})
    schema, missing = resolve(renamed, dict(FIELD_IDS))
    assert schema.ids == FIELD_IDS and missing == []
    assert schema.name_of("amount") == "Price"


def test_a_deleted_or_retyped_required_property_is_missing_and_never_re_guessed():
    deleted = ds_properties("description", "date", "category", "currency", "type")
    deleted["Amount"] = {"id": "other-number", "type": "number"}  # a new column with the old name
    assert resolve(deleted, dict(FIELD_IDS))[1] == ["amount"]

    retyped = ds_properties()
    retyped["Amount"]["type"] = "rich_text"
    assert resolve(retyped, dict(FIELD_IDS))[1] == ["amount"]


def test_a_second_number_column_does_not_move_the_mapping():
    properties = {**ds_properties(), "Tip": {"id": "tip", "type": "number"}}
    assert resolve(properties, dict(FIELD_IDS))[0].ids["amount"] == FIELD_IDS["amount"]


def test_two_unnamed_number_columns_without_a_map_are_ambiguous():
    properties = ds_properties(names={"amount": "Price"})
    properties["Tip"] = {"id": "tip", "type": "number"}
    assert resolve(properties, {})[1] == ["amount"]


def test_without_a_map_a_renamed_select_is_found_by_its_options():
    properties = ds_properties(names={"currency": "Money", "type": "Kind"})
    properties["Money"]["select"] = {"options": [{"name": "THB"}, {"name": "MMK"}]}
    properties["Kind"]["select"] = {"options": [{"name": "Expense"}, {"name": "Income"}]}
    schema, _ = resolve(properties, {})
    assert (schema.ids["currency"], schema.ids["type"]) == (FIELD_IDS["currency"], FIELD_IDS["type"])


def test_a_map_saved_for_another_database_is_ignored():
    assert stored_fields({"target_id": "another-db", "fields": FIELD_IDS}, DB) == {}
    dashed = f"{DB[:8]}-{DB[8:12]}-{DB[12:16]}-{DB[16:20]}-{DB[20:]}"
    assert stored_fields({"target_id": DB, "fields": FIELD_IDS}, dashed) == FIELD_IDS


# --- the storage against a fake Notion ---------------------------------------------------

class FakeNotion:
    def __init__(self, properties, pages=()):
        self.properties = properties
        self.store = {p["id"]: p for p in pages}
        self.retrieves = 0
        self.schema_updates = []
        self.created = []
        self.page_updates = []
        self.queries = []

    # data_sources
    async def retrieve(self, data_source_id):
        self.retrieves += 1
        return {"properties": dict(self.properties)}

    async def update(self, data_source_id, properties):
        self.schema_updates.append(properties)
        add_properties(self.properties, properties)

    async def query(self, data_source_id, **body):
        self.queries.append(body)
        return {"results": list(self.store.values()), "next_cursor": None, "has_more": False}

    # pages
    async def create(self, parent, properties):
        self.created.append(properties)
        return {"id": "new-page"}

    async def page_retrieve(self, page_id):
        return self.store[page_id]

    async def page_update(self, page_id, **kwargs):
        self.page_updates.append(kwargs)
        update_page(self.store[page_id]["properties"], kwargs.get("properties", {}))


def storage(fake, schema_map=None):
    saved, statuses = [], []

    async def on_schema(schema_map):
        saved.append(schema_map)

    async def on_status(status):
        statuses.append(status)

    from services.notion.notion_storage_service import NotionStorageService

    service = NotionStorageService(token="t", database_id=DB, schema_map=schema_map,
                                   on_schema=on_schema, on_status=on_status)
    service._data_source_id = "ds"
    service.client = SimpleNamespace(
        data_sources=SimpleNamespace(retrieve=fake.retrieve, update=fake.update, query=fake.query),
        pages=SimpleNamespace(create=fake.create, retrieve=fake.page_retrieve, update=fake.page_update),
    )
    return service, saved, statuses


def a_page(page_id="p-1", names=None):
    return {"id": page_id, "parent": {"type": "data_source_id", "data_source_id": "ds"}, "properties": with_ids({
        "Name": {"title": [{"plain_text": "Lunch"}]},
        "Amount": {"number": 120},
        "Date": {"date": {"start": "2026-11-05"}},
        "Category": {"select": {"name": "Food"}},
        "Currency": {"select": {"name": "MMK"}},
        "Type": {"select": {"name": "expense"}},
    }, names=names)}


@pytest.mark.parametrize("field, new_name", [
    ("description", "What"), ("amount", "Price"), ("date", "When"),
    ("category", "Group"), ("currency", "Money"), ("type", "Kind"),
])
async def test_renaming_any_property_keeps_reads_writes_and_the_summary_working(field, new_name):
    names = {field: new_name}
    fake = FakeNotion(ds_properties(names=names), pages=[a_page(names=names)])
    service, _, _ = storage(fake, schema_map={"target_id": DB, "fields": dict(FIELD_IDS)})

    [record] = await service.get_all(EntryFilter())
    assert (record.description, record.amount, record.date) == ("Lunch", 120, date(2026, 11, 5))
    assert (record.category, record.currency, record.type) == ("Food", "MMK", "expense")
    assert (await service.get_one("p-1")).amount == 120

    await service.insert_many([ExpenseData(date="2026-11-06", amount=50, description="Tea", category="Food")])
    assert set(fake.created[0]) == set(FIELD_IDS.values())  # keyed by id, not by name
    await service.update("p-1", {"amount": 99})
    assert fake.page_updates[0]["properties"] == {FIELD_IDS["amount"]: {"number": 99}}
    assert fake.schema_updates == []  # nothing looked missing

    totals = await service.get_summary(date(2026, 11, 1), date(2026, 11, 30))
    assert totals.currencies["MMK"].expense_units == 99  # MMK has no minor units
    expected_sort = new_name if field == "date" else "Date"
    assert fake.queries[-1]["sorts"] == [{"property": expected_sort, "direction": "descending"}]


async def test_a_deleted_required_property_is_schema_broken():
    fake = FakeNotion(ds_properties("description", "date", "category", "currency", "type"), pages=[a_page()])
    service, _, statuses = storage(fake, schema_map={"target_id": DB, "fields": dict(FIELD_IDS)})

    with pytest.raises(StorageSchemaBrokenError) as info:
        await service.get_all(EntryFilter())
    assert info.value.missing == ["amount"]
    assert statuses == ["schema_broken"]
    assert fake.queries == []  # nothing was read with a stale id


async def test_a_legacy_config_resolves_and_saves_the_map_once():
    fake = FakeNotion(ds_properties(), pages=[a_page()])
    service, saved, _ = storage(fake, schema_map=None)

    await service.get_all(EntryFilter())
    assert saved == [{"target_id": service.database_id, "fields": FIELD_IDS}]

    # The next request starts from the saved map, and the schema check is cached.
    again, saved_again, _ = storage(fake, schema_map=saved[0])
    await again.get_all(EntryFilter())
    assert saved_again == [] and fake.retrieves == 1


async def test_repair_recreates_a_deleted_property_and_remaps_it():
    properties = ds_properties("description", "date", "category", "currency", "type")
    properties["Amount"] = {"id": "users-text", "type": "rich_text"}  # the name is taken now
    fake = FakeNotion(properties)
    service, saved, statuses = storage(fake, schema_map={"target_id": DB, "fields": dict(FIELD_IDS)})

    await service.repair()

    assert list(fake.schema_updates[0]) == ["Amount (Sati)"]
    assert saved[-1]["fields"]["amount"] == "new-Amount (Sati)"
    assert statuses[-1] == "ready"
    await service.get_all(EntryFilter())  # usable again


async def test_the_map_is_saved_on_the_config_row(db):
    user = User(google_sub="g-h2", default_storage_provider="notion")
    db.add(user)
    await db.flush()
    config = UserStorageConfig(user_id=user.id, provider="notion", target_id=DB, storage_status="ready",
                               encrypted_credentials=encrypt_credentials({"access_token": "t"}))
    db.add(config)
    await db.commit()

    service = build_notion_storage(db, config)
    fake = FakeNotion(ds_properties(names={"amount": "Price"}), pages=[a_page(names={"amount": "Price"})])
    service._data_source_id = "ds"
    service.client = SimpleNamespace(data_sources=SimpleNamespace(retrieve=fake.retrieve, query=fake.query))

    # "Price" can't be found by name, but it is the only number column.
    await service.get_all(EntryFilter())

    await db.refresh(config)
    assert config.schema_map == {"target_id": service.database_id, "fields": FIELD_IDS}


def test_repair_route_dispatches_to_notion():
    from services.notion.notion_storage_service import NotionStorageService

    class StubNotion(NotionStorageService):
        repairs = 0

        def __init__(self):
            pass

        async def repair(self):
            StubNotion.repairs += 1

    class StubConfigService:
        async def get_status(self, user_id):
            return {"connected": True, "provider": "notion", "status": "ready"}

    stub = StubNotion()
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, default_storage_provider="notion")
    app.dependency_overrides[get_repairable_storage] = lambda: stub
    app.dependency_overrides[get_storage_config_service] = StubConfigService
    try:
        response = TestClient(app).post("/api/v1/storage/repair")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 200
    assert response.json()["provider"] == "notion"
    assert StubNotion.repairs == 1


def test_schema_broken_is_409_for_notion_too():
    from tests.test_storage_write_error import ENTRY, client_raising

    try:
        response = client_raising(StorageSchemaBrokenError(["amount"])).post("/api/v1/entries", json=ENTRY)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 409
    assert response.json() == {"code": "schema_broken", "missing": ["amount"]}
