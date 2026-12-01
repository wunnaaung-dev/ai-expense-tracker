from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from notion_client import APIResponseError
from notion_client.errors import APIErrorCode

from schemas.expense import EntryFilter
from services.notion import notion_storage_service
from services.notion.notion_storage_service import NotionStorageService
from services.notion.property_config import parse_notion_page
from services.storage.errors import RecordNotFoundError, StorageWriteError
from tests.notion_fixtures import add_properties, ds_properties, schema, update_page, with_ids

# Every property the database is expected to have, so no backfill runs by accident.
PROPERTIES = ds_properties()
SCHEMA = schema()


def not_found() -> APIResponseError:
    return APIResponseError(APIErrorCode.ObjectNotFound, 404, "not found", httpx.Headers(), "")


# A row of the database under test, as pages.retrieve reports its parent.
PARENT = {"type": "data_source_id", "data_source_id": "ds", "database_id": "db"}


def page(page_id, description="Lunch", amount=120, day=22, category="Food",
         currency="THB", entry_type="expense", parent=PARENT):
    return {
        "id": page_id,
        "parent": parent,
        "properties": with_ids({
            "Name": {"title": [{"text": {"content": description}}]},
            "Amount": {"number": amount},
            "Date": {"date": {"start": date(2026, 10, day).isoformat()}},
            "Category": {"select": {"name": category}},
            "Currency": {"select": {"name": currency}},
            "Type": {"select": {"name": entry_type}},
        }),
    }


class FakePages:
    def __init__(self, store):
        self.store = store
        self.updates = []

    async def retrieve(self, page_id):
        if page_id not in self.store:
            raise not_found()
        return self.store[page_id]

    async def update(self, page_id, **kwargs):
        if page_id not in self.store:
            raise not_found()
        self.updates.append((page_id, kwargs))
        if "properties" in kwargs:
            update_page(self.store[page_id]["properties"], kwargs["properties"])
        if kwargs.get("in_trash"):
            return self.store.pop(page_id)  # a trashed page disappears from every query
        return self.store[page_id]


class FakeDataSources:
    def __init__(self, properties, store):
        self.properties = properties
        self.store = store
        self.updates = []
        self.queries = []

    async def retrieve(self, data_source_id):
        return {"properties": dict(self.properties)}

    async def update(self, data_source_id, properties):
        self.updates.append(properties)
        add_properties(self.properties, properties)

    async def query(self, data_source_id, **body):
        self.queries.append(body)
        return {"results": list(self.store.values()), "next_cursor": None}


class FakeDatabases:
    async def retrieve(self, database_id):
        return {"data_sources": [{"id": "ds"}]}


def notion_with(properties=None, pages=(), **kwargs):
    store = {p["id"]: p for p in pages}
    properties = dict(PROPERTIES if properties is None else properties)
    service = NotionStorageService(token="t", database_id="db", **kwargs)
    service._data_source_id = "ds"
    service.client = SimpleNamespace(
        pages=FakePages(store),
        data_sources=FakeDataSources(properties, store),
        databases=FakeDatabases(),
    )
    return service


# --- get_one ----------------------------------------------------------------------

async def test_get_one_returns_the_record_and_its_page_id():
    service = notion_with(pages=[page("p-1")])

    record = await service.get_one("p-1")

    assert record.id == "p-1"
    assert (record.description, record.amount, record.date) == ("Lunch", 120, date(2026, 10, 22))
    assert (record.category, record.currency, record.type) == ("Food", "THB", "expense")


async def test_get_one_is_not_found_for_an_unknown_or_trashed_page():
    service = notion_with(pages=[page("p-1")])
    with pytest.raises(RecordNotFoundError):
        await service.get_one("nope")

    await service.delete("p-1")
    with pytest.raises(RecordNotFoundError):
        await service.get_one("p-1")


# --- update -----------------------------------------------------------------------

async def test_update_sends_only_the_changed_properties():
    service = notion_with(pages=[page("p-1")])

    await service.update("p-1", {"amount": 150, "category": "Transportation"})

    # Keyed by property id, so a renamed property still gets its value.
    assert service.client.pages.updates == [("p-1", {"properties": {
        "a1": {"number": 150},
        "c1": {"select": {"name": "Transportation"}},
    }})]
    assert service.client.data_sources.updates == []  # nothing was missing


async def test_update_rewrites_a_value_the_encoder_builds_from_the_merged_record():
    # The title encoder reads description, not amount: a partial patch must still
    # produce a complete value for whichever property it touches.
    service = notion_with(pages=[page("p-1", description="Lunch")])

    await service.update("p-1", {"description": "Brunch"})

    assert service.client.pages.updates[0][1]["properties"] == {
        "title": {"title": [{"text": {"content": "Brunch"}}]}
    }


async def test_update_is_not_found_for_an_unknown_page():
    service = notion_with()
    with pytest.raises(RecordNotFoundError):
        await service.update("nope", {"amount": 1})
    assert service.client.pages.updates == []


async def test_update_with_nothing_sent_writes_nothing():
    service = notion_with(pages=[page("p-1")])
    await service.update("p-1", {})
    assert service.client.pages.updates == []


async def test_update_backfills_missing_properties_first():
    service = notion_with(properties=ds_properties("description", "amount", "date", "category"),
                          pages=[page("p-1")])

    await service.update("p-1", {"currency": "USD"})

    assert list(service.client.data_sources.updates[0]) == ["Currency", "Type", "Sati ID"]
    # Written under the id Notion gave the new property.
    assert service.client.pages.updates[0][1]["properties"] == {"new-Currency": {"select": {"name": "USD"}}}


async def test_update_reports_a_failed_write():
    service = notion_with(pages=[page("p-1")])

    async def explode(page_id, **kwargs):
        raise APIResponseError("validation_error", 400, "bad", httpx.Headers(), "")

    service.client.pages.update = explode
    with pytest.raises(StorageWriteError, match="bad"):
        await service.update("p-1", {"amount": 1})


# --- delete -----------------------------------------------------------------------

async def test_delete_trashes_the_page_so_reads_stop_returning_it():
    service = notion_with(pages=[page("p-1"), page("p-2", description="Taxi")])

    await service.delete("p-1")

    assert service.client.pages.updates == [("p-1", {"in_trash": True})]
    records = await service.get_all(EntryFilter())
    assert [record.description for record in records] == ["Taxi"]


async def test_delete_is_not_found_for_an_unknown_page():
    service = notion_with()
    with pytest.raises(RecordNotFoundError):
        await service.delete("nope")
    assert service.client.pages.updates == []


# --- only this database's rows are records (M1) -------------------------------------

@pytest.mark.parametrize("foreign", [
    # The page the database sits in: trashing it would trash the database too.
    page("parent-page", parent={"type": "page_id", "page_id": "root"}),
    page("other-row", parent={"type": "data_source_id", "data_source_id": "other-ds", "database_id": "other"}),
    page("old-other-row", parent={"type": "database_id", "database_id": "other"}),
    page("workspace-page", parent={"type": "workspace", "workspace": True}),
    {**page("trashed-row"), "in_trash": True},
    page("no-parent", parent=None),
], ids=lambda p: p["id"])
async def test_a_page_outside_this_database_is_not_found(foreign):
    service = notion_with(pages=[foreign])

    with pytest.raises(RecordNotFoundError):
        await service.get_one(foreign["id"])
    with pytest.raises(RecordNotFoundError):
        await service.update(foreign["id"], {"amount": 1})
    with pytest.raises(RecordNotFoundError):
        await service.delete(foreign["id"])
    assert service.client.pages.updates == []


@pytest.mark.parametrize("parent", [
    PARENT,
    {"type": "data_source_id", "data_source_id": "d-s", "database_id": "db"},  # dashes don't matter
    {"type": "database_id", "database_id": "db"},  # the shape before data sources
], ids=["data_source", "dashed", "database"])
async def test_a_row_of_this_database_is_found_whatever_the_parent_shape(parent):
    service = notion_with(pages=[page("p-1", parent=parent)])

    await service.update("p-1", {"amount": 5})
    await service.delete("p-1")

    assert [update[0] for update in service.client.pages.updates] == ["p-1", "p-1"]


# --- insert retries (429/502/503/504) ----------------------------------------------

class CreatePages:
    """FakePages that can also create, failing a scripted number of times first."""

    def __init__(self, failures):
        self.failures = failures  # remaining failures before the create succeeds
        self.attempts = 0

    async def create(self, parent, properties):
        self.attempts += 1
        if self.failures > 0:
            self.failures -= 1
            raise rate_limited()
        return {"id": "page-1"}


def rate_limited() -> APIResponseError:
    return APIResponseError(APIErrorCode.RateLimited, 429, "rate limited", httpx.Headers(), "")


def retry_service(failures: int) -> NotionStorageService:
    service = NotionStorageService(token="t", database_id="db")
    service._data_source_id = "ds"
    service.client = SimpleNamespace(pages=CreatePages(failures))
    return service


@pytest.fixture
def no_sleep(monkeypatch):
    """Skip the real backoff; record what would have been slept instead."""
    slept = []

    async def pause(seconds):
        slept.append(seconds)

    monkeypatch.setattr(notion_storage_service, "_pause", pause)
    return slept


async def test_transient_error_is_retried_until_it_succeeds(no_sleep):
    service = retry_service(failures=2)

    result = await service._insert_one(expense_item(), SCHEMA)

    assert result.status == "success"
    assert service.client.pages.attempts == 3  # 2 failures + the success
    assert len(no_sleep) == 2


async def test_transient_error_gives_up_after_three_retries(no_sleep):
    service = retry_service(failures=99)

    result = await service._insert_one(expense_item(), SCHEMA)

    assert result.status == "failed"
    assert service.client.pages.attempts == 4  # the first try + 3 retries


async def test_a_client_error_is_not_retried(no_sleep):
    service = NotionStorageService(token="t", database_id="db")
    service._data_source_id = "ds"

    class BadPages:
        attempts = 0

        async def create(self, parent, properties):
            self.attempts += 1
            raise not_found()

    service.client = SimpleNamespace(pages=BadPages())

    result = await service._insert_one(expense_item(), SCHEMA)

    assert result.status == "failed"
    assert service.client.pages.attempts == 1
    assert no_sleep == []


def test_retry_delay_prefers_retry_after_and_caps_it():
    headers = httpx.Headers({"Retry-After": "3"})
    assert notion_storage_service._retry_delay(0, headers) == 3.0
    assert notion_storage_service._retry_delay(0, httpx.Headers({"Retry-After": "999"})) == 10.0
    assert notion_storage_service._retry_delay(0, httpx.Headers({"Retry-After": "nonsense"})) >= 0.5


def test_retry_delay_backs_off_with_jitter():
    delays = [notion_storage_service._retry_delay(0, None) for _ in range(20)]
    assert all(0.5 <= delay < 0.75 for delay in delays)  # 0.5 * 2**0 + [0, 0.25)
    second = notion_storage_service._retry_delay(1, None)
    assert 1.0 <= second < 1.25


def expense_item():
    from schemas.expense import ExpenseData

    return ExpenseData(date="2026-10-22", amount=120.0, description="Lunch", category="Food")


# --- reading real Notion payloads (H1) ------------------------------------------------

def text_segment(content, bold=False):
    return {
        "type": "text",
        "text": {"content": content, "link": None},
        "annotations": {"bold": bold, "italic": False, "code": False, "color": "default"},
        "plain_text": content,
        "href": None,
    }


def mention_segment(plain_text):
    return {
        "type": "mention",
        "mention": {"type": "page", "page": {"id": "mentioned-page"}},
        "annotations": {"bold": False, "italic": False, "code": False, "color": "default"},
        "plain_text": plain_text,
        "href": "https://www.notion.so/mentioned-page",
    }


def notion_page(page_id="p-real", **overrides):
    """A page as the Notion API returns it: typed property objects with ids, plain_text on titles."""
    properties = {
        "Name": {"id": "title", "type": "title", "title": [text_segment("Lunch")]},
        "Amount": {"id": "a1", "type": "number", "number": 120},
        "Date": {"id": "d1", "type": "date", "date": {"start": "2026-11-30", "end": None, "time_zone": None}},
        "Category": {"id": "c1", "type": "select", "select": {"id": "s1", "name": "Food", "color": "red"}},
        "Currency": {"id": "c2", "type": "select", "select": {"id": "s2", "name": "MMK", "color": "blue"}},
        "Type": {"id": "t1", "type": "select", "select": {"id": "s3", "name": "income", "color": "green"}},
    }
    for name, value in overrides.items():
        if value is None:
            properties.pop(name)
        else:
            properties[name] = {**properties[name], **value}
    return {"object": "page", "id": page_id, "parent": PARENT, "in_trash": False, "properties": properties}


def test_parse_reads_a_normal_row():
    record = parse_notion_page(notion_page(), SCHEMA)

    assert (record.id, record.description, record.amount, record.date) == (
        "p-real", "Lunch", 120, date(2026, 11, 30)
    )
    assert (record.category, record.currency, record.type) == ("Food", "MMK", "income")


def test_parse_skips_a_page_with_an_empty_date(caplog):
    assert parse_notion_page(notion_page(Date={"date": None}), SCHEMA) is None
    assert "p-real" in caplog.text and "Date" in caplog.text


def test_parse_skips_a_page_without_a_date_property():
    assert parse_notion_page(notion_page(Date=None), SCHEMA) is None


def test_parse_keeps_the_calendar_day_of_a_date_with_a_time():
    when = {"start": "2026-11-30T10:00:00.000+07:00", "end": None, "time_zone": None}
    assert parse_notion_page(notion_page(Date={"date": when}), SCHEMA).date == date(2026, 11, 30)


def test_parse_skips_a_malformed_date():
    assert parse_notion_page(notion_page(Date={"date": {"start": "30/11/2026"}}), SCHEMA) is None


def test_parse_skips_a_page_with_an_empty_amount(caplog):
    assert parse_notion_page(notion_page(Amount={"number": None}), SCHEMA) is None
    assert "Amount" in caplog.text


def test_parse_keeps_a_zero_amount():
    assert parse_notion_page(notion_page(Amount={"number": 0}), SCHEMA).amount == 0.0


def test_parse_defaults_an_empty_category_to_general():
    assert parse_notion_page(notion_page(Category={"select": None}), SCHEMA).category == "General"


def test_parse_reads_a_mention_only_title():
    record = parse_notion_page(notion_page(Name={"title": [mention_segment("Grab ride")]}), SCHEMA)
    assert record.description == "Grab ride"


def test_parse_joins_every_title_segment_in_order():
    segments = [text_segment("Dinner at "), text_segment("Sushi", bold=True), text_segment(" with "),
                mention_segment("Team page")]
    assert parse_notion_page(notion_page(Name={"title": segments}), SCHEMA).description == "Dinner at Sushi with Team page"


def test_parse_reads_an_empty_title_as_empty():
    assert parse_notion_page(notion_page(Name={"title": []}), SCHEMA).description == ""


def test_parse_reads_a_segment_without_plain_text():
    # The shape build_properties writes.
    record = parse_notion_page(notion_page(Name={"title": [{"text": {"content": "Coffee"}}]}), SCHEMA)
    assert record.description == "Coffee"


async def test_get_all_skips_an_unreadable_page_and_keeps_the_rest(caplog):
    service = notion_with(pages=[notion_page("good"), notion_page("broken", Date={"date": None})])

    records = await service.get_all(EntryFilter())

    assert [record.id for record in records] == ["good"]
    assert "broken" in caplog.text


async def test_get_one_and_update_report_an_unreadable_page_as_not_found():
    service = notion_with(pages=[notion_page("broken", Amount={"number": None})])

    with pytest.raises(RecordNotFoundError):
        await service.get_one("broken")
    with pytest.raises(RecordNotFoundError):
        await service.update("broken", {"description": "Fixed"})
    assert service.client.pages.updates == []


# --- typed provider errors (H5) -------------------------------------------------------

from notion_client.errors import RequestTimeoutError  # noqa: E402

from services.storage.errors import (  # noqa: E402
    StoragePermissionError,
    StorageRateLimitedError,
    StorageReadError,
    StorageWriteUncertainError,
)


def api_error(code, status, headers=None):
    return APIResponseError(code, status, "notion says no", httpx.Headers(headers or {}), "")


def failing_query(service, exc):
    async def query(data_source_id, **body):
        raise exc
    service.client.data_sources.query = query


async def test_get_all_rate_limited_keeps_retry_after():
    service = notion_with(pages=[page("p-1")])
    failing_query(service, api_error(APIErrorCode.RateLimited, 429, {"Retry-After": "4"}))
    with pytest.raises(StorageRateLimitedError) as info:
        await service.get_all(EntryFilter())
    assert info.value.retry_after == 4.0


async def test_get_all_with_a_revoked_token_needs_notion_permission():
    service = notion_with(pages=[page("p-1")])
    failing_query(service, api_error(APIErrorCode.Unauthorized, 401))
    with pytest.raises(StoragePermissionError) as info:
        await service.get_all(EntryFilter())
    assert info.value.provider == "notion"


@pytest.mark.parametrize("exc", [
    api_error(APIErrorCode.ServiceUnavailable, 503),
    RequestTimeoutError(),
    httpx.ConnectError("refused"),
])
async def test_get_all_outage_is_a_read_error(exc):
    service = notion_with(pages=[page("p-1")])
    failing_query(service, exc)
    with pytest.raises(StorageReadError):
        await service.get_all(EntryFilter())


async def test_update_timeout_may_have_landed():
    service = notion_with(pages=[page("p-1")])

    async def timed_out(page_id, **kwargs):
        raise RequestTimeoutError()
    service.client.pages.update = timed_out

    with pytest.raises(StorageWriteUncertainError):
        await service.update("p-1", {"amount": 99})


from schemas.expense import ExpenseData  # noqa: E402


async def test_insert_returns_the_page_id_and_stores_the_chosen_id_in_sati_id():
    # The services pick an id before every write (for pending claims and client_id retries);
    # the page id addresses the record from then on, the chosen id goes into "Sati ID".
    service = notion_with(pages=[])
    sent = []

    async def create(parent, properties):
        sent.append(properties)
        return {"id": "page-1"}
    service.client.pages.create = create
    item = ExpenseData(date=date(2026, 11, 12), amount=50, description="tea", category="Food", id="pre-chosen")

    results = await service.insert_many([item])

    assert results[0].status == "success" and results[0].data.id == "page-1"
    assert sent[0]["e1"] == {"rich_text": [{"text": {"content": "pre-chosen"}}]}  # keyed by property id


# --- entry ids and uncertain writes (M4) ---------------------------------------------

import asyncio  # noqa: E402

from services.storage.errors import WRITE_UNCERTAIN  # noqa: E402


class ScriptedPages:
    """pages.create that raises each scripted error in turn, then succeeds."""

    def __init__(self, *errors):
        self.errors = list(errors)
        self.attempts = 0

    async def create(self, parent, properties):
        self.attempts += 1
        if self.errors:
            raise self.errors.pop(0)
        return {"id": f"page-{self.attempts}"}


def scripted_service(*errors):
    service = notion_with()
    service.client.pages = ScriptedPages(*errors)
    return service


@pytest.mark.parametrize("errors", [
    [RequestTimeoutError()],
    [httpx.ReadTimeout("slow")],
    [api_error(APIErrorCode.ServiceUnavailable, 503)] * 4,  # still 503 after every retry
    [api_error(APIErrorCode.InternalServerError, 500)],
], ids=["timeout", "network", "503-after-retries", "500"])
async def test_an_unanswered_insert_is_uncertain_not_failed(no_sleep, errors):
    result = await scripted_service(*errors)._insert_one(expense_item(), SCHEMA)
    assert (result.status, result.error) == ("failed", WRITE_UNCERTAIN)


async def test_a_refused_insert_is_a_plain_failure(no_sleep):
    result = await scripted_service(api_error(APIErrorCode.ValidationError, 400))._insert_one(expense_item(), SCHEMA)
    assert result.status == "failed" and result.error != WRITE_UNCERTAIN


async def test_a_batch_where_everything_may_have_landed_is_uncertain(no_sleep):
    service = scripted_service(RequestTimeoutError(), RequestTimeoutError())
    with pytest.raises(StorageWriteUncertainError):
        await service.insert_many([expense_item(), expense_item()])


async def test_a_partly_uncertain_batch_reports_per_item(no_sleep):
    service = scripted_service(RequestTimeoutError())  # only the first create times out
    service.semaphore = asyncio.Semaphore(1)  # one create at a time, so the timeout hits the first

    results = await service.insert_many([expense_item(), expense_item()])

    assert [(r.status, r.error) for r in results] == [("failed", WRITE_UNCERTAIN), ("success", None)]


def sati_page(page_id, entry_id):
    p = page(page_id)
    p["properties"]["Sati ID"] = {"id": "e1", "rich_text": [{"plain_text": entry_id}]}
    return p


async def test_find_by_entry_id_queries_the_sati_id_property_by_id():
    service = notion_with(pages=[sati_page("page-9", "client-1")])

    record = await service.find_by_entry_id("client-1")

    assert record.id == "page-9"  # the record is still addressed by its page id
    assert service.client.data_sources.queries[-1]["filter"] == {
        "property": "e1", "rich_text": {"equals": "client-1"},
    }


async def test_find_by_entry_id_is_none_when_nothing_matches():
    service = notion_with(pages=[])
    assert await service.find_by_entry_id("client-1") is None


async def test_find_by_entry_id_is_none_without_the_property_and_never_queries():
    service = notion_with(properties=ds_properties("description", "amount", "date", "category", "currency", "type"))
    assert await service.find_by_entry_id("client-1") is None
    assert service.client.data_sources.queries == []


async def test_repair_also_adds_the_missing_optional_properties():
    service = notion_with(properties=ds_properties("description", "amount", "date", "category", "currency", "type"))

    await service.repair()

    assert list(service.client.data_sources.updates[-1]) == ["Sati ID"]
