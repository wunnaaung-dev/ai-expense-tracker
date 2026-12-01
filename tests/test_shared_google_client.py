"""One httpx.AsyncClient per request for every Google (Sheets/Drive/OAuth) call.

The wiring is exercised end to end: a real route, the real dependencies, and a
MockTransport that answers Google so no test ever touches the network.
"""

import time
from datetime import date
from types import SimpleNamespace

import httpx
import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient

from constants.storage_providers import GOOGLE_SHEETS_PROVIDER
from constants.storage_status import STATUS_READY
from core import dependencies
from core.crypto import encrypt_credentials
from core.db import get_db
from core.dependencies import (
    get_default_storage_config,
    get_auth_service,
    get_google_http_client,
    get_sheets_provisioning_service,
    get_sheets_storage,
    get_storage_service,
)
from core.security import get_current_user
from main import app
from models.storage import UserStorageConfig
from models.users import User
from schemas.expense import EntryCreate
from services.google import google_api
from services.google.google_api import REQUEST_TIMEOUT_SECONDS, GoogleApi
from services.google_sheets.column_manager import clear_column_cache
from services.google_sheets.storage import GoogleSheetsStorage
from services.google_sheets.schema import (
    FIELD_BY_NAME,
    META_FIELD_KEY,
    META_SCHEMA_KEY,
    META_SHEET_KEY,
    META_SHEET_VALUE,
    SCHEMA_VERSION,
)
from services.storage.errors import StorageWriteError
from services.storage.user_storage import get_storage_config

from tests.test_entries import FailingStorage, FakeExtractor, entry_service
from tests.test_expense_schema import RecordingStorage

SPREADSHEET = "sheet-shared-1"
SHEET_ID = 42


# --- a canned Google, served through MockTransport --------------------------------

def _column_metadata() -> list[dict]:
    """Developer Metadata for the tab plus one column per field, indexes in order."""
    metadata = [
        {"metadataKey": META_SHEET_KEY, "metadataValue": META_SHEET_VALUE, "location": {"sheetId": SHEET_ID}},
        # A current sheet: without this the resolve would try its one-off schema upgrade.
        {"metadataKey": META_SCHEMA_KEY, "metadataValue": SCHEMA_VERSION, "location": {"spreadsheet": True}},
    ]
    for index, name in enumerate(FIELD_BY_NAME):
        metadata.append({
            "metadataKey": META_FIELD_KEY,
            "metadataValue": name,
            "location": {
                "dimensionRange": {"sheetId": SHEET_ID, "dimension": "COLUMNS",
                                   "startIndex": index, "endIndex": index + 1}
            },
        })
    return metadata


class GoogleWiring:
    """Records the clients the dependency builds and the calls made through them."""

    def __init__(self):
        self.created: list[httpx.AsyncClient] = []
        self.seen: list[str] = []

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.seen.append(f"{request.method} {request.url.host}{request.url.path}")
        if request.url.host == "www.googleapis.com":  # Drive: "is the file still there"
            return httpx.Response(200, json={"id": SPREADSHEET, "trashed": False})
        if request.url.path.endswith("developerMetadata:search"):
            return httpx.Response(200, json={
                "matchedDeveloperMetadata": [{"developerMetadata": meta} for meta in _column_metadata()]
            })
        if request.url.path.endswith("values:batchGetByDataFilter"):
            return httpx.Response(200, json={"valueRanges": [{"valueRange": {"values": []}}]})
        raise AssertionError(f"unexpected Google call: {request.method} {request.url}")

    def build(self, **kwargs) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(self.handler), **kwargs)
        self.created.append(client)
        return client

    @staticmethod
    def no_own_client(**kwargs):
        raise AssertionError("GoogleApi opened its own client; the request's shared client was not used")


@pytest.fixture
def google_wiring(monkeypatch) -> GoogleWiring:
    """Route every client construction through a MockTransport.

    `no_own_client` makes the no-client path fail loudly: if any Google call in
    a request skipped the shared client, the test would see this error (or a
    real network attempt) instead of a green run.
    """
    wiring = GoogleWiring()
    monkeypatch.setattr(dependencies, "httpx", SimpleNamespace(AsyncClient=wiring.build))
    monkeypatch.setattr(google_api, "httpx", SimpleNamespace(AsyncClient=wiring.no_own_client))
    return wiring


# --- one client per request, closed afterwards -------------------------------------

def test_two_dependency_asks_in_one_request_share_one_client(google_wiring):
    """FastAPI caches the dependency per request, so both slots get the same client."""
    probe = FastAPI()

    @probe.get("/probe")
    async def probe_route(
        first: httpx.AsyncClient = Depends(get_google_http_client),
        second: httpx.AsyncClient = Depends(get_google_http_client),
    ):
        assert first is second, "one request must yield exactly one client"
        await GoogleApi("token", http_client=first).get_file("f1")
        await GoogleApi("token", http_client=second).get_file("f2")
        return {"ok": True}

    response = TestClient(probe).get("/probe")

    assert response.status_code == 200, response.text
    assert len(google_wiring.created) == 1  # one construction for the whole request
    assert len(google_wiring.seen) == 2  # both Google calls went through it
    assert google_wiring.created[0].is_closed  # and it is closed once the request is over
    assert google_wiring.created[0].timeout.read == REQUEST_TIMEOUT_SECONDS


async def test_real_route_uses_one_shared_client_and_closes_it(
    google_wiring, session_factory, monkeypatch
):
    """GET /api/v1/expense makes every Sheets/Drive call of the request share one client."""
    clear_column_cache()
    async with session_factory() as db:
        user = User(google_sub="google-shared-client", default_storage_provider=GOOGLE_SHEETS_PROVIDER)
        db.add(user)
        await db.flush()
        db.add(UserStorageConfig(
            user_id=user.id,
            provider=GOOGLE_SHEETS_PROVIDER,
            encrypted_credentials=encrypt_credentials(
                {"access_token": "at", "expires_at": time.time() + 3600}
            ),
            target_id=SPREADSHEET,
            storage_status=STATUS_READY,
        ))
        await db.commit()
        user_id = user.id

    async def override_db():
        async with session_factory() as session:
            yield session

    async def override_user():
        return SimpleNamespace(id=user_id, default_storage_provider=GOOGLE_SHEETS_PROVIDER)

    monkeypatch.setitem(app.dependency_overrides, get_db, override_db)
    monkeypatch.setitem(app.dependency_overrides, get_current_user, override_user)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as client:
        response = await client.get("/api/v1/expense")

    assert response.status_code == 200, response.text
    # Drive check + developer-metadata search + grid read: all on the one client.
    assert len(google_wiring.seen) >= 3
    assert len(google_wiring.created) == 1
    shared = google_wiring.created[0]
    assert shared.is_closed  # dependency teardown ran after the response
    assert shared.timeout.read == REQUEST_TIMEOUT_SECONDS


# --- GoogleApi's side of the contract ---------------------------------------------

async def test_google_api_never_closes_an_injected_client():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "f", "trashed": False})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    api = GoogleApi("token", http_client=client)

    await api.get_file("f")

    assert client.is_closed is False  # the owner (the request) closes it, not GoogleApi
    assert api.call_count == 1
    # Authorization travels per call, never as a default header on the client.
    assert client.headers.get("Authorization") is None
    assert seen[0].headers["Authorization"] == "Bearer token"
    await client.aclose()


async def test_without_a_client_google_api_still_opens_and_closes_its_own(monkeypatch):
    seen: list[httpx.Request] = []
    built: list[httpx.AsyncClient] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "f", "trashed": False})

    def build(**kwargs) -> httpx.AsyncClient:
        client = httpx.AsyncClient(transport=httpx.MockTransport(handler), **kwargs)
        built.append(client)
        return client

    monkeypatch.setattr(google_api, "httpx", SimpleNamespace(AsyncClient=build))
    api = GoogleApi("token")  # no client: callers outside a request, and tests

    await api.get_file("f")

    assert len(built) == 1
    assert built[0].is_closed  # its own client, closed by its own context manager
    assert api.call_count == 1
    assert seen[0].headers["Authorization"] == "Bearer token"


# --- the client is threaded through every wiring site ------------------------------

async def test_every_wiring_site_receives_the_injected_client(db):
    user = User(google_sub="google-wiring", default_storage_provider=GOOGLE_SHEETS_PROVIDER)
    db.add(user)
    await db.flush()
    db.add(UserStorageConfig(
        user_id=user.id,
        provider=GOOGLE_SHEETS_PROVIDER,
        encrypted_credentials=encrypt_credentials({"access_token": "at", "expires_at": time.time() + 3600}),
        target_id=SPREADSHEET,
        storage_status=STATUS_READY,
    ))
    await db.commit()
    config = await get_storage_config(db, user.id, GOOGLE_SHEETS_PROVIDER)
    client = httpx.AsyncClient()

    try:
        storage = await get_storage_service(
        db=db, current_user=user, http_client=client,
        config=await get_default_storage_config(db=db, current_user=user),
    )
        assert storage.api._http_client is client

        sheets = await get_sheets_storage(db=db, current_user=user, http_client=client)
        assert sheets.api._http_client is client

        provisioning = get_sheets_provisioning_service(db=db, http_client=client)
        api = await provisioning._api_factory(config)  # the factory provisioning calls per flow
        assert api._http_client is client

        auth = get_auth_service(db=db, provisioning=provisioning, http_client=client)
        assert auth._google_http_client is client  # delete_account's revoke uses it too
    finally:
        await client.aclose()


# --- the save_many log line ---------------------------------------------------------

def _batch() -> list[EntryCreate]:
    return [
        EntryCreate(type="expense", amount=200, currency="MMK", date=date(2026, 11, 12),
                    category="Transportation", description="ကားခ", payment_channel="Cash", source="text"),
        EntryCreate(type="expense", amount=10000, currency="MMK", date=date(2026, 11, 12),
                    category="Food", description="ထမင်းစား", payment_channel="Cash", source="text"),
    ]


def _save_many_lines(caplog) -> list[str]:
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "services.entries.entry_service" and record.getMessage().startswith("save_many")
    ]


async def test_save_many_logs_one_line_with_elapsed_and_storage_calls(caplog):
    service, _, _ = entry_service(FakeExtractor(None))
    storage = RecordingStorage()
    storage.call_count = 4  # what GoogleSheetsStorage reports via its property

    with caplog.at_level("INFO", logger="services.entries.entry_service"):
        response = await service.save_many(_batch(), storage)

    assert [result.status for result in response.results] == ["success", "success"]
    lines = _save_many_lines(caplog)
    assert len(lines) == 1
    assert lines[0].startswith("save_many entries=2 storage_calls=4 elapsed_ms=")
    elapsed = int(lines[0].split("elapsed_ms=")[1])
    assert elapsed >= 0


async def test_save_many_still_logs_one_line_when_the_write_fails(caplog):
    service, _, _ = entry_service(FakeExtractor(None))
    storage = FailingStorage()
    storage.call_count = 2

    with caplog.at_level("INFO", logger="services.entries.entry_service"):
        with pytest.raises(StorageWriteError):
            await service.save_many(_batch(), storage)

    lines = _save_many_lines(caplog)
    assert len(lines) == 1
    assert lines[0].startswith("save_many entries=2 storage_calls=2 elapsed_ms=")


# --- the counter the log reads ------------------------------------------------------

def test_call_count_reads_the_api_counter():
    storage = GoogleSheetsStorage(api=SimpleNamespace(call_count=5), spreadsheet_id=SPREADSHEET, user_id=1)
    assert storage.call_count == 5


def test_call_count_is_zero_without_a_counter():
    # Test fakes stand in for GoogleApi without carrying the counter.
    storage = GoogleSheetsStorage(api=object(), spreadsheet_id=SPREADSHEET, user_id=1)
    assert storage.call_count == 0
