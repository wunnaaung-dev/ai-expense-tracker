from typing import Optional

import httpx
from notion_client import APIResponseError
from notion_client.errors import HTTPResponseError, RequestTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from constants.storage_providers import DEMO_PROVIDER, GOOGLE_SHEETS_PROVIDER
from constants.storage_status import STATUS_NONE, STATUS_READY
from core.crypto import encrypt_credentials
from models.storage import UserStorageConfig
from models.users import User
from schemas.storage import StorageProvidersResponse, StorageStatusResponse, StorageSwitchResponse
from services.notion.notion_storage_service import (
    NoSharedNotionPageError,
    classify_notion_error,
    is_invalid_token_error,
)
from services.notion.provisioning import NotionProvisioningService
from services.storage.errors import StorageIsDefaultError, StorageNotReadyError
from services.storage.user_storage import NOTION_PROVIDER, get_notion_config, get_storage_config


class InvalidNotionTokenError(Exception):
    """Raised when the Notion integration token is invalid or restricted."""


class NotionSetupError(Exception):
    """Raised when a Notion database cannot be created or verified."""


class StorageConfigService:
    def __init__(self, db: AsyncSession, notion_provisioning: Optional[NotionProvisioningService] = None):
        self.db = db
        self.notion_provisioning = notion_provisioning

    async def get_status(self, user_id: int) -> StorageStatusResponse:
        config = await get_notion_config(self.db, user_id)
        if not config:
            return StorageStatusResponse(connected=False)
        # A Notion login without a database yet reports its status so the client can offer setup.
        return StorageStatusResponse(
            connected=config.storage_status == STATUS_READY and bool(config.target_id),
            provider=config.provider,
            target_id=config.target_id,
            connected_at=config.connected_at,
            status=config.storage_status,
        )

    async def list_providers(self, user: User) -> StorageProvidersResponse:
        """Every provider's state and the default, replacing the split /storage and /storage/status."""
        if getattr(user, "is_demo", False):
            return StorageProvidersResponse(
                default_storage_provider=DEMO_PROVIDER,
                providers=[
                    StorageStatusResponse(
                        connected=True,
                        provider=DEMO_PROVIDER,
                        target_id="demo-sandbox",
                        connected_at=user.created_at,
                        status=STATUS_READY,
                    ),
                    StorageStatusResponse(connected=False, provider=NOTION_PROVIDER, status=STATUS_NONE),
                    StorageStatusResponse(connected=False, provider=GOOGLE_SHEETS_PROVIDER, status=STATUS_NONE),
                ],
            )
        providers = []
        for provider in (NOTION_PROVIDER, GOOGLE_SHEETS_PROVIDER):
            config = await get_storage_config(self.db, user.id, provider)
            if config is None:
                providers.append(StorageStatusResponse(connected=False, provider=provider, status=STATUS_NONE))
                continue
            providers.append(StorageStatusResponse(
                connected=config.storage_status == STATUS_READY and bool(config.target_id),
                provider=provider,
                target_id=config.target_id,
                connected_at=config.connected_at,
                status=config.storage_status,
            ))
        return StorageProvidersResponse(
            default_storage_provider=user.default_storage_provider, providers=providers,
        )

    async def set_default_provider(self, user: User, provider: str) -> StorageSwitchResponse:
        """Where new entries go from now on. Existing records stay where they are (nothing is copied)."""
        config = await get_storage_config(self.db, user.id, provider)
        storage_status = config.storage_status if config else STATUS_NONE
        if config is None or storage_status != STATUS_READY or not config.target_id:
            raise StorageNotReadyError(storage_status)

        if user.default_storage_provider != provider:
            user.default_storage_provider = provider
            await self.db.commit()
        return StorageSwitchResponse(
            default_storage_provider=provider,
            storage=StorageStatusResponse(
                connected=True,
                provider=config.provider,
                target_id=config.target_id,
                connected_at=config.connected_at,
                status=config.storage_status,
            ),
        )

    async def connect_notion(self, user_id: int, token: str) -> str:
        """Store a pasted integration token, then set the database up the way OAuth users do.

        Returns `ready`, or `provisioning` while another setup holds the lease. The
        token is checked first, so a bad one never replaces a working one. A stored
        database is reused while it exists and replaced only when it is gone; an
        outage or 429 propagates as its typed 503 and creates nothing.
        """
        if self.notion_provisioning is None:
            raise RuntimeError("connect_notion needs the Notion provisioning service")
        await _translated(self.notion_provisioning.verify_token(token))

        config = await get_notion_config(self.db, user_id)
        encrypted = encrypt_credentials({"access_token": token})
        if config:
            config.encrypted_credentials = encrypted
        else:
            config = UserStorageConfig(
                user_id=user_id,
                provider=NOTION_PROVIDER,
                encrypted_credentials=encrypted,
                storage_status=STATUS_NONE,
            )
            self.db.add(config)
        await self.db.commit()
        return await _translated(self.notion_provisioning.setup(config))

    async def disconnect_notion(self, user: User) -> None:
        # Refused while Notion is the default: deleting the row would leave every
        # entry/listing call answering storage_not_ready. Switching the default first
        # (PUT /storage/default) is explicit, since records are never copied across.
        if user.default_storage_provider == NOTION_PROVIDER:
            raise StorageIsDefaultError(NOTION_PROVIDER)
        config = await get_notion_config(self.db, user.id)
        if config:
            await self.db.delete(config)
            await self.db.commit()


async def _translated(awaitable):
    """A Notion setup call, with its failures in the shape PUT /storage/notion answers."""
    try:
        return await awaitable
    except NoSharedNotionPageError:
        raise
    except (HTTPResponseError, RequestTimeoutError, httpx.TransportError) as exc:
        if isinstance(exc, APIResponseError) and is_invalid_token_error(exc):
            raise InvalidNotionTokenError("Invalid Notion token") from exc
        typed = classify_notion_error(exc, writing=False)
        if typed is not None:
            raise typed from exc  # 503 storage_read_failed / rate_limited
        raise NotionSetupError(
            "Could not create Notion database. Share a page with the integration."
        ) from exc
    except RuntimeError as exc:  # a created database without a data source
        raise NotionSetupError(str(exc)) from exc
