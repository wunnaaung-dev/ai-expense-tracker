from types import SimpleNamespace
from typing import List

import pytest
from fastapi.testclient import TestClient

from core.dependencies import get_storage_service
from core.security import get_current_user
from main import app
from schemas.expense import BatchResult, EntryFilter, ExpenseData
from services.notion.notion_storage_service import NotionStorageService
from tests.notion_fixtures import schema
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.errors import StorageWriteError

ITEM = ExpenseData(date="2026-10-19", amount=120, description="lunch")


class FailingStorage(StorageStrategy):
    async def insert_many(self, items: List[ExpenseData]) -> List[BatchResult]:
        raise StorageWriteError("backend down")

    async def get_all(self, filters: EntryFilter) -> List[ExpenseData]:
        return []

    async def get_one(self, record_id: str) -> ExpenseData:
        raise StorageWriteError("backend down")

    async def update(self, record_id: str, changes) -> None:
        raise StorageWriteError("backend down")

    async def delete(self, record_id: str) -> None:
        raise StorageWriteError("backend down")


@pytest.fixture
def client():
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, default_currency="THB")
    app.dependency_overrides[get_storage_service] = FailingStorage
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_storage_write_failure_returns_502_with_code(client):
    response = client.post("/api/v1/entries", json={
        "type": "expense", "amount": 120, "currency": "THB", "date": "2026-10-19",
        "category": "Food", "payment_channel": "Cash", "source": "text",
    })
    assert response.status_code == 502
    assert response.json()["code"] == "storage_write_failed"


def test_sync_backup_endpoint_is_gone(client):
    # POST no longer has a handler; the path matches PATCH/DELETE /expense/{record_id},
    # so FastAPI reports 405 (method not allowed) rather than 404.
    assert client.post("/api/v1/expense/sync-backup").status_code in (404, 405)


def _notion_with_results(results):
    service = NotionStorageService.__new__(NotionStorageService)

    async def schema_with_every_property():
        return schema()

    async def fake_insert_one(item, _schema):
        return results.pop(0)

    service._ensure_properties = schema_with_every_property

    service._insert_one = fake_insert_one
    return service


async def test_notion_all_failed_raises_storage_write_error():
    failed = BatchResult(filename="", status="failed", data=ITEM, error="boom")
    service = _notion_with_results([failed, failed])
    with pytest.raises(StorageWriteError):
        await service.insert_many([ITEM, ITEM])


async def test_notion_partial_failure_stays_per_item():
    ok = BatchResult(filename="", status="success", data=ITEM)
    failed = BatchResult(filename="", status="failed", data=ITEM, error="boom")
    service = _notion_with_results([ok, failed])
    results = await service.insert_many([ITEM, ITEM])
    assert [r.status for r in results] == ["success", "failed"]


# --- typed provider errors and the catch-all (H5) -------------------------------------

from services.google.errors import GooglePermissionError  # noqa: E402
from services.storage.errors import (  # noqa: E402
    StoragePermissionError,
    StorageRateLimitedError,
    StorageReadError,
    StorageWriteUncertainError,
)

ENTRY = {
    "type": "expense", "amount": 120, "currency": "THB", "date": "2026-10-19",
    "category": "Food", "payment_channel": "Cash", "source": "text",
}


def client_raising(exc):
    class RaisingStorage(FailingStorage):
        async def insert_many(self, items):
            raise exc

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1, default_currency="THB")
    app.dependency_overrides[get_storage_service] = RaisingStorage
    return TestClient(app, raise_server_exceptions=False)


@pytest.mark.parametrize("exc, status, body", [
    (StorageReadError("Google API error 503"), 503,
     {"code": "storage_read_failed", "message": "Google API error 503"}),
    (StorageWriteUncertainError("timed out"), 503,
     {"code": "storage_write_uncertain", "message": "timed out"}),
    (GooglePermissionError("revoked"), 403, {"code": "needs_permission", "provider": "google_sheets"}),
    (StoragePermissionError("revoked", provider="notion"), 403, {"code": "needs_permission", "provider": "notion"}),
    (StorageRateLimitedError(2.5), 503, {"code": "rate_limited", "retry_after": 3}),
])
def test_typed_storage_errors_have_their_documented_body(exc, status, body):
    try:
        response = client_raising(exc).post("/api/v1/entries", json=ENTRY)
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == status
    assert response.json() == body


def test_unhandled_error_is_internal_error_with_cors_headers(caplog):
    origin = "http://localhost:5173"
    try:
        response = client_raising(RuntimeError("secret detail")).post(
            "/api/v1/entries", json=ENTRY, headers={"Origin": origin}
        )
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 500
    assert response.json() == {"code": "internal_error"}  # no detail leaks to the client
    assert response.headers.get("access-control-allow-origin") == origin  # the browser can read it
    assert "secret detail" in caplog.text  # but the log has it
