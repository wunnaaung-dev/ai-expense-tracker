"""Pasted-token Notion connect: only a database that is really gone is replaced (M2)."""
from types import SimpleNamespace

import httpx
import pytest
from notion_client import APIResponseError
from notion_client.errors import APIErrorCode, RequestTimeoutError

from services.notion.notion_storage_service import _api
from services.storage import storage_config_service
from services.storage.errors import StorageRateLimitedError, StorageReadError
from services.storage.storage_config_service import InvalidNotionTokenError, StorageConfigService

EXISTING = "11111111-1111-1111-1111-111111111111"


def api_error(code, status, headers=None):
    return APIResponseError(code, status, "notion says no", httpx.Headers(headers or {}), "")


@pytest.fixture
def resolve(monkeypatch):
    """Run _resolve_database_id against a stored target whose verify_access raises `exc`."""
    created = []

    def run(exc):
        class FakeStorage:
            def __init__(self, token, database_id):
                self.database_id = database_id

            async def verify_access(self):
                # Through the real _api, so the error is classified the way production sees it.
                async def call():
                    raise exc
                await _api(call())

        monkeypatch.setattr(storage_config_service, "NotionStorageService", FakeStorage)
        service = StorageConfigService(db=None)

        async def create(token):
            created.append(token)
            return "new-db"
        service._create_and_verify_database = create
        return service._resolve_database_id("token", SimpleNamespace(target_id=EXISTING))

    return run, created


async def test_a_deleted_database_is_replaced(resolve):
    run, created = resolve
    assert await run(api_error(APIErrorCode.ObjectNotFound, 404)) == "new-db"
    assert created == ["token"]


@pytest.mark.parametrize("exc, typed", [
    (api_error(APIErrorCode.ServiceUnavailable, 503), StorageReadError),
    (api_error(APIErrorCode.InternalServerError, 500), StorageReadError),
    (RequestTimeoutError(), StorageReadError),
    (httpx.ConnectError("refused"), StorageReadError),
    (api_error(APIErrorCode.RateLimited, 429, {"Retry-After": "3"}), StorageRateLimitedError),
], ids=["503", "500", "timeout", "network", "429"])
async def test_a_transient_failure_never_creates_a_second_database(resolve, exc, typed):
    run, created = resolve
    with pytest.raises(typed):
        await run(exc)
    assert created == []


async def test_another_notion_error_propagates_without_creating(resolve):
    run, created = resolve
    with pytest.raises(APIResponseError):
        await run(api_error(APIErrorCode.ValidationError, 400))
    assert created == []


@pytest.mark.parametrize("code, status", [
    (APIErrorCode.Unauthorized, 401),
    (APIErrorCode.RestrictedResource, 403),
])
async def test_a_revoked_token_is_reported_as_invalid(resolve, code, status):
    run, created = resolve
    with pytest.raises(InvalidNotionTokenError):
        await run(api_error(code, status))
    assert created == []
