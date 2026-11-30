from datetime import datetime, timezone

from notion_client import APIResponseError, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from constants.storage_status import STATUS_NONE, STATUS_READY
from core.crypto import encrypt_credentials
from models.storage import UserStorageConfig
from models.users import User
from schemas.storage import StorageStatusResponse, StorageSwitchResponse
from services.notion.notion_storage_service import (
    NoSharedNotionPageError,
    NotionStorageService,
    create_expense_database,
    find_parent_page_id,
    is_invalid_token_error,
    is_not_found_error,
)
from services.storage.errors import StorageIsDefaultError, StorageNotReadyError, StoragePermissionError
from services.storage.user_storage import NOTION_PROVIDER, get_notion_config, get_storage_config


class InvalidNotionTokenError(Exception):
    """Raised when the Notion integration token is invalid or restricted."""


class NotionSetupError(Exception):
    """Raised when a Notion database cannot be created or verified."""


class StorageConfigService:
    def __init__(self, db: AsyncSession):
        self.db = db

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

    async def connect_notion(self, user_id: int, token: str) -> StorageStatusResponse:
        config = await get_notion_config(self.db, user_id)
        database_id = await self._resolve_database_id(token, config)
        encrypted = encrypt_credentials({"access_token": token})

        now = datetime.now(timezone.utc)
        if config:
            config.encrypted_credentials = encrypted
            config.target_id = database_id
            config.connected_at = now
        else:
            config = UserStorageConfig(
                user_id=user_id,
                provider=NOTION_PROVIDER,
                encrypted_credentials=encrypted,
                target_id=database_id,
            )
            self.db.add(config)
        config.storage_status = STATUS_READY
        config.status_changed_at = now

        await self.db.commit()
        await self.db.refresh(config)
        return StorageStatusResponse(
            connected=True,
            provider=config.provider,
            target_id=config.target_id,
            connected_at=config.connected_at,
            status=config.storage_status,
        )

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

    async def _resolve_database_id(
        self,
        token: str,
        config: UserStorageConfig | None,
    ) -> str:
        if config and config.target_id:
            try:
                service = NotionStorageService(token=token, database_id=config.target_id)
                await service.verify_access()
                return service.database_id
            except StoragePermissionError as exc:
                raise InvalidNotionTokenError("Invalid Notion token") from exc
            except APIResponseError as exc:
                # Only a database that is really gone is replaced. Anything else (an
                # outage, a 429) propagates as its typed error: creating a new database
                # on a blip would repoint target_id and hide the user's history.
                if not is_not_found_error(exc):
                    raise

        return await self._create_and_verify_database(token)

    async def _create_and_verify_database(self, token: str) -> str:
        client = AsyncClient(auth=token)
        try:
            parent_page_id = await find_parent_page_id(client)
            database_id = await create_expense_database(client, parent_page_id)
            service = NotionStorageService(token=token, database_id=database_id)
            await service.verify_access()
            return service.database_id
        except NoSharedNotionPageError:
            raise
        except StoragePermissionError as exc:  # verify_access types a revoked token
            raise InvalidNotionTokenError("Invalid Notion token") from exc
        except APIResponseError as exc:
            if is_invalid_token_error(exc):
                raise InvalidNotionTokenError("Invalid Notion token") from exc
            raise NotionSetupError(
                "Could not create Notion database. Share a page with the integration."
            ) from exc
        except Exception as exc:
            raise NotionSetupError(
                "Could not create Notion database. Share a page with the integration."
            ) from exc
