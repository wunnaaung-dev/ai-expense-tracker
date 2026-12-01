"""Pasted-token Notion connect, routed through the same setup as OAuth (M2, S2).

Only a database that is really gone is replaced; an outage or 429 creates nothing
and propagates as its typed 503; a bad token is a 400 and never replaces a good one.
"""
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from notion_client import APIResponseError
from notion_client.errors import APIErrorCode, RequestTimeoutError

from constants.storage_status import STATUS_FAILED, STATUS_PROVISIONING, STATUS_READY
from core.crypto import decrypt_credentials, encrypt_credentials
from models.storage import UserStorageConfig
from models.users import User
from services.notion.provisioning import NotionProvisioningService
from services.storage.errors import StorageRateLimitedError, StorageReadError
from services.storage.storage_config_service import (
    InvalidNotionTokenError,
    NotionSetupError,
    StorageConfigService,
)
from services.storage.user_storage import get_notion_config
from tests.test_notion_provisioning import FakeNotion

EXISTING = "db-existing"


def api_error(code, status, headers=None):
    return APIResponseError(code, status, "notion says no", httpx.Headers(headers or {}), "")


class TokenNotion(FakeNotion):
    """FakeNotion plus users.me (the token check) and a scriptable retrieve failure."""

    def __init__(self):
        super().__init__()
        self.users = self
        self.me_error: Exception | None = None
        self.retrieve_error: Exception | None = None

    async def me(self):
        if self.me_error:
            raise self.me_error
        return {"object": "user", "type": "bot"}

    async def retrieve(self, database_id):
        if self.retrieve_error:
            raise self.retrieve_error
        return await super().retrieve(database_id)


async def setup_user(db, target_id=EXISTING, status=STATUS_READY):
    user = User(notion_user_id="n1", default_storage_provider="notion")
    db.add(user)
    await db.flush()
    db.add(UserStorageConfig(
        user_id=user.id, provider="notion",
        encrypted_credentials=encrypt_credentials({"access_token": "old-token"}),
        target_id=target_id, storage_status=status,
        status_changed_at=datetime.now(timezone.utc),
    ))
    await db.commit()
    return user


def service_for(db, fake):
    return StorageConfigService(db, NotionProvisioningService(db, lambda token: fake))


async def stored(db, user):
    config = await get_notion_config(db, user.id)
    await db.refresh(config)
    return config


async def test_a_stored_database_that_still_exists_is_reused(db):
    user = await setup_user(db)
    fake = TokenNotion()
    fake.databases_by_id[EXISTING] = {"id": EXISTING, "data_sources": [{"id": "ds"}]}

    assert await service_for(db, fake).connect_notion(user.id, "new-token") == STATUS_READY

    config = await stored(db, user)
    assert (config.target_id, config.storage_status, fake.create_calls) == (EXISTING, STATUS_READY, 0)
    assert decrypt_credentials(config.encrypted_credentials)["access_token"] == "new-token"


async def test_a_deleted_database_is_replaced(db):
    user = await setup_user(db)
    fake = TokenNotion()  # EXISTING is unknown: retrieve answers ObjectNotFound

    assert await service_for(db, fake).connect_notion(user.id, "new-token") == STATUS_READY

    config = await stored(db, user)
    assert (config.target_id, fake.create_calls) == ("db-1", 1)


async def test_a_first_connect_creates_the_row_and_the_database(db):
    user = User(notion_user_id="n2", default_storage_provider="google_sheets")
    db.add(user)
    await db.commit()

    assert await service_for(db, TokenNotion()).connect_notion(user.id, "token") == STATUS_READY
    assert (await stored(db, user)).target_id == "db-1"


@pytest.mark.parametrize("exc, typed", [
    (api_error(APIErrorCode.ServiceUnavailable, 503), StorageReadError),
    (api_error(APIErrorCode.InternalServerError, 500), StorageReadError),
    (RequestTimeoutError(), StorageReadError),
    (httpx.ConnectError("refused"), StorageReadError),
    (api_error(APIErrorCode.RateLimited, 429, {"Retry-After": "3"}), StorageRateLimitedError),
], ids=["503", "500", "timeout", "network", "429"])
async def test_a_transient_failure_never_creates_a_second_database(db, exc, typed):
    user = await setup_user(db)
    fake = TokenNotion()
    fake.retrieve_error = exc

    with pytest.raises(typed):
        await service_for(db, fake).connect_notion(user.id, "new-token")

    config = await stored(db, user)
    assert fake.create_calls == 0
    assert (config.target_id, config.storage_status) == (EXISTING, STATUS_READY)  # untouched


@pytest.mark.parametrize("code, status", [
    (APIErrorCode.Unauthorized, 401),
    (APIErrorCode.RestrictedResource, 403),
])
async def test_a_bad_token_is_refused_and_never_replaces_the_stored_one(db, code, status):
    user = await setup_user(db)
    fake = TokenNotion()
    fake.me_error = api_error(code, status)

    with pytest.raises(InvalidNotionTokenError):
        await service_for(db, fake).connect_notion(user.id, "bad-token")

    config = await stored(db, user)
    assert decrypt_credentials(config.encrypted_credentials)["access_token"] == "old-token"
    assert fake.create_calls == 0


async def test_a_setup_already_running_is_reported_as_provisioning(db):
    user = await setup_user(db, status=STATUS_PROVISIONING)  # a live lease (just started)
    fake = TokenNotion()  # the stored database is gone, so it would have to create one

    assert await service_for(db, fake).connect_notion(user.id, "new-token") == STATUS_PROVISIONING
    assert fake.create_calls == 0


async def test_a_failure_after_the_lease_gives_it_back_as_failed(db):
    user = await setup_user(db)
    fake = TokenNotion()  # the stored database is gone...
    fake.create_error = api_error(APIErrorCode.ValidationError, 400)  # ...and creating one fails

    with pytest.raises(NotionSetupError):
        await service_for(db, fake).connect_notion(user.id, "new-token")

    assert (await stored(db, user)).storage_status == STATUS_FAILED  # not stuck in provisioning


async def test_an_outage_after_the_lease_is_still_a_typed_503(db):
    user = await setup_user(db)
    fake = TokenNotion()
    fake.create_error = api_error(APIErrorCode.ServiceUnavailable, 503)

    with pytest.raises(StorageReadError):
        await service_for(db, fake).connect_notion(user.id, "new-token")

    assert (await stored(db, user)).storage_status == STATUS_FAILED


async def test_an_expired_lease_is_taken_over(db):
    user = await setup_user(db, status=STATUS_PROVISIONING)
    config = await get_notion_config(db, user.id)
    config.status_changed_at = datetime.now(timezone.utc) - timedelta(hours=1)
    await db.commit()

    assert await service_for(db, TokenNotion()).connect_notion(user.id, "new-token") == STATUS_READY


# --- the route ------------------------------------------------------------------------

from types import SimpleNamespace  # noqa: E402

from fastapi.testclient import TestClient  # noqa: E402

from core.dependencies import get_storage_config_service  # noqa: E402
from core.security import get_current_user  # noqa: E402
from main import app  # noqa: E402


@pytest.mark.parametrize("outcome, status_code, body", [
    (STATUS_PROVISIONING, 409, {"code": "provisioning_in_progress", "status": STATUS_PROVISIONING}),
    (InvalidNotionTokenError("bad"), 400, {"detail": "Invalid Notion token"}),
    (StorageReadError("Notion is down"), 503, None),
])
def test_put_notion_maps_each_outcome(outcome, status_code, body):
    class Service:
        async def connect_notion(self, user_id, token):
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[get_storage_config_service] = Service
    try:
        response = TestClient(app).put("/api/v1/storage/notion", json={"token": "t"})
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == status_code
    if body is not None:
        assert response.json() == body
    else:
        assert response.json()["code"] == "storage_read_failed"


# --- GET /storage/providers (S5) --------------------------------------------------------

from constants.storage_status import STATUS_NEEDS_PERMISSION  # noqa: E402


async def add_row(db, user, provider, status, target_id):
    db.add(UserStorageConfig(
        user_id=user.id, provider=provider,
        encrypted_credentials=encrypt_credentials({"access_token": "t"}),
        target_id=target_id, storage_status=status,
    ))
    await db.commit()


def by_provider(response):
    return {item.provider: item for item in response.providers}


async def test_providers_for_a_google_only_user(db):
    user = User(google_sub="g", default_storage_provider="google_sheets")
    db.add(user)
    await db.commit()
    await add_row(db, user, "google_sheets", STATUS_READY, "sheet-1")

    response = await StorageConfigService(db).list_providers(user)

    assert response.default_storage_provider == "google_sheets"
    assert [item.provider for item in response.providers] == ["notion", "google_sheets"]
    notion, sheets = by_provider(response)["notion"], by_provider(response)["google_sheets"]
    assert (notion.connected, notion.status, notion.target_id) == (False, "none", None)
    assert (sheets.connected, sheets.status, sheets.target_id) == (True, STATUS_READY, "sheet-1")


@pytest.mark.parametrize("status", ["none", STATUS_NEEDS_PERMISSION])
async def test_providers_for_a_notion_user_without_a_database(db, status):
    user = User(notion_user_id="n", default_storage_provider="notion")
    db.add(user)
    await db.commit()
    await add_row(db, user, "notion", status, None)

    notion = by_provider(await StorageConfigService(db).list_providers(user))["notion"]
    assert (notion.connected, notion.status) == (False, status)


@pytest.mark.parametrize("default", ["notion", "google_sheets"])
async def test_providers_when_both_are_ready(db, default):
    user = User(google_sub="g", notion_user_id="n", default_storage_provider=default)
    db.add(user)
    await db.commit()
    await add_row(db, user, "notion", STATUS_READY, "db-1")
    await add_row(db, user, "google_sheets", STATUS_READY, "sheet-1")

    response = await StorageConfigService(db).list_providers(user)

    assert response.default_storage_provider == default
    assert all(item.connected for item in response.providers)


def test_providers_route_returns_the_service_answer():
    from schemas.storage import StorageProvidersResponse, StorageStatusResponse

    class Service:
        async def list_providers(self, user):
            return StorageProvidersResponse(
                default_storage_provider="google_sheets",
                providers=[StorageStatusResponse(connected=False, provider="notion", status="none")],
            )

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=1)
    app.dependency_overrides[get_storage_config_service] = Service
    try:
        response = TestClient(app).get("/api/v1/storage/providers")
    finally:
        app.dependency_overrides.clear()
    assert response.status_code == 200
    assert response.json()["default_storage_provider"] == "google_sheets"
    assert response.json()["providers"][0]["provider"] == "notion"
