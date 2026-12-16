from typing import Any, AsyncIterator, Dict, Optional, Union

import httpx
from fastapi import Depends
from notion_client import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from constants.storage_providers import DEMO_PROVIDER, GOOGLE_SHEETS_PROVIDER, NOTION_PROVIDER
from constants.storage_status import STATUS_NEEDS_PERMISSION, STATUS_NONE, STATUS_READY
from core.config import settings
from core.crypto import decrypt_credentials
from core.db import get_db
from core.security import get_current_user
from models.storage import UserStorageConfig
from models.users import User
from services.auth.auth_service import AuthService
from services.dedup.hash_checker import DuplicateChecker
from services.demo.ai_key_service import DemoAiKeyService
from services.demo.ai_reads import DemoAiReads
from services.demo.dedup import DemoDuplicateChecker
from services.demo.extractor import DemoExtractor
from services.demo.mapping import NoOpColumnMappingStrategy
from services.demo.storage import DemoStorage
from services.entries.entry_defaults import EntryDefaults
from services.entries.entry_service import EntryService
from services.extraction.abstract_audio_extraction_strategy import AudioExtractionStrategy
from services.extraction.abstract_image_extraction_strategy import ImageExtractionStrategy
from services.extraction.abstract_text_extraction_strategy import TextExtractionStrategy
from services.extraction.ai_budget import AiBudget
from services.extraction.ai_key_service import AiKeyService
from services.extraction.ai_reads import AiReads
from services.extraction.gemini_extractor import GeminiExtractor
from services.google.credentials import get_google_access_token
from services.google.errors import GooglePermissionError
from services.google.google_api import REQUEST_TIMEOUT_SECONDS, GoogleApi
from services.google_sheets.storage import GoogleSheetsStorage
from services.google_sheets.provisioning import SheetsProvisioningService
from services.importer.abstract_mapping_strategy import ColumnMappingStrategy
from services.importer.import_service import ImportService
from services.insights.insights_service import InsightsService
from services.notion.notion_storage_service import NotionStorageService
from services.notion.provisioning import NotionProvisioningService
from services.settings.settings_service import SettingsService
from services.storage import record_cache
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.record_cache import StorageTag
from services.storage.errors import StorageNotReadyError
from services.storage.storage_config_service import StorageConfigService
from services.storage.user_storage import get_storage_config, set_storage_status


async def get_google_http_client() -> AsyncIterator[httpx.AsyncClient]:
    """ONE httpx client per request for every Google (Sheets/Drive/OAuth) call.

    Without it each call opened a fresh connection (a TCP+TLS handshake to
    Google), and one batch save makes about six of them. FastAPI caches this
    per request, so every dependency below shares the instance, and the
    `async with` closes it after the response is sent.
    """
    async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT_SECONDS) as client:
        yield client


def get_sheets_provisioning_service(
    db: AsyncSession = Depends(get_db),
    http_client: httpx.AsyncClient = Depends(get_google_http_client),
) -> SheetsProvisioningService:
    async def api_factory(config: UserStorageConfig) -> GoogleApi:
        token = await get_google_access_token(db, config, http_client=http_client)
        return GoogleApi(token, http_client=http_client)

    return SheetsProvisioningService(db, api_factory)


async def build_sheets_storage(
    db: AsyncSession,
    config: UserStorageConfig,
    http_client: httpx.AsyncClient,
) -> GoogleSheetsStorage:
    try:
        token = await get_google_access_token(db, config, http_client=http_client)
    except GooglePermissionError:
        await set_storage_status(db, config, STATUS_NEEDS_PERMISSION)
        raise

    async def on_status(status: str) -> None:
        await set_storage_status(db, config, status)

    return GoogleSheetsStorage(
        api=GoogleApi(token, http_client=http_client),
        spreadsheet_id=config.target_id,
        user_id=config.user_id,
        on_status=on_status,
    )


def build_notion_storage(db: AsyncSession, config: UserStorageConfig) -> NotionStorageService:
    """The user's Notion database, saving its property map and schema status back to `config`."""

    async def on_schema(schema_map: Dict[str, Any]) -> None:
        config.schema_map = schema_map
        await db.commit()

    async def on_status(status: str) -> None:
        await set_storage_status(db, config, status)

    return NotionStorageService(
        token=decrypt_credentials(config.encrypted_credentials)["access_token"],
        database_id=config.target_id,
        schema_map=config.schema_map,
        on_schema=on_schema,
        on_status=on_status,
    )


async def get_default_storage_config(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> Optional[UserStorageConfig]:
    """The config row of the user's default provider, loaded once per request.

    FastAPI caches a dependency per request, so the storage, its cache tag and
    repair all share this one query.
    """
    if getattr(current_user, "is_demo", False):
        return None
    return await get_storage_config(db, current_user.id, current_user.default_storage_provider)


async def get_repairable_storage(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    config: Optional[UserStorageConfig] = Depends(get_default_storage_config),
    http_client: httpx.AsyncClient = Depends(get_google_http_client),
) -> Union[GoogleSheetsStorage, NotionStorageService]:
    """The default provider's storage regardless of schema state (used by repair)."""
    provider = current_user.default_storage_provider
    if config is None or not config.target_id:
        raise StorageNotReadyError(config.storage_status if config else STATUS_NONE)
    if provider == NOTION_PROVIDER:
        return build_notion_storage(db, config)
    return await build_sheets_storage(db, config, http_client)


async def get_sheets_storage(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    http_client: httpx.AsyncClient = Depends(get_google_http_client),
) -> GoogleSheetsStorage:
    """The user's spreadsheet regardless of schema state (used by repair)."""
    config = await get_storage_config(db, current_user.id, GOOGLE_SHEETS_PROVIDER)
    if config is None or not config.target_id:
        raise StorageNotReadyError(config.storage_status if config else STATUS_NONE)
    return await build_sheets_storage(db, config, http_client)


def get_auth_service(
    db: AsyncSession = Depends(get_db),
    provisioning: SheetsProvisioningService = Depends(get_sheets_provisioning_service),
    http_client: httpx.AsyncClient = Depends(get_google_http_client),
) -> AuthService:
    return AuthService(db, provisioning, google_http_client=http_client)


def get_notion_provisioning_service(
    db: AsyncSession = Depends(get_db),
) -> NotionProvisioningService:
    return NotionProvisioningService(db, lambda token: AsyncClient(auth=token))


def get_storage_config_service(
    db: AsyncSession = Depends(get_db),
    notion_provisioning: NotionProvisioningService = Depends(get_notion_provisioning_service),
) -> StorageConfigService:
    return StorageConfigService(db, notion_provisioning)


async def get_storage_service(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    config: Optional[UserStorageConfig] = Depends(get_default_storage_config),
    http_client: httpx.AsyncClient = Depends(get_google_http_client),
) -> StorageStrategy:
    """The backend for the user's default provider, only once it's ready."""
    if getattr(current_user, "is_demo", False):
        return DemoStorage(current_user._session)
    provider = current_user.default_storage_provider
    storage_status = config.storage_status if config else STATUS_NONE
    if config is None or storage_status != STATUS_READY or not config.target_id:
        raise StorageNotReadyError(storage_status)

    if provider == NOTION_PROVIDER:
        return build_notion_storage(db, config)
    if provider == GOOGLE_SHEETS_PROVIDER:
        return await build_sheets_storage(db, config, http_client)
    raise StorageNotReadyError(STATUS_NONE)


async def get_storage_tag(
    current_user: User = Depends(get_current_user),
    config: Optional[UserStorageConfig] = Depends(get_default_storage_config),
) -> StorageTag:
    """(provider, target_id) the current default storage reads from; tags the cached records.

    `get_storage_service` is resolved before this and raises StorageNotReadyError when
    the row isn't ready, so a request never reaches its handler with a stale tag.
    """
    if getattr(current_user, "is_demo", False):
        return (DEMO_PROVIDER, current_user.demo_id)
    return (current_user.default_storage_provider, config.target_id if config else "")


async def get_insights_service(
    current_user: User = Depends(get_current_user),
    storage: StorageStrategy = Depends(get_storage_service),
    tag: StorageTag = Depends(get_storage_tag),
) -> InsightsService:
    return InsightsService(storage, current_user, tag)


def get_duplicate_checker(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> DuplicateChecker:
    if getattr(current_user, "is_demo", False):
        return DemoDuplicateChecker(current_user._session)
    return DuplicateChecker(db, current_user.id)

def get_entry_defaults(
    current_user: User = Depends(get_current_user),
) -> EntryDefaults:
    return EntryDefaults(current_user)

def get_settings_service(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> SettingsService:
    if getattr(current_user, "is_demo", False):
        return SettingsService(None, current_user)
    return SettingsService(db, current_user)

def get_gemini_extractor(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> GeminiExtractor:
    """One extractor per request (FastAPI caches it), counting calls against the daily cap
    and picking each read's key (own key or a free trial read)."""
    if getattr(current_user, "is_demo", False):
        session = current_user._session
        demo_reads = DemoAiReads(db, session, session.client_ip)
        return DemoExtractor(GeminiExtractor(budget=None, reads=demo_reads))
    reads = AiReads(db, current_user.id)
    # One lock for both: they run statements on the request's one session.
    budget = AiBudget(db, current_user.id, settings.ai_daily_call_limit, lock=reads.lock)
    return GeminiExtractor(budget=budget, reads=reads)


def get_ai_key_service(
    db: AsyncSession = Depends(get_db),
    current_user: User = Depends(get_current_user),
    http_client: httpx.AsyncClient = Depends(get_google_http_client),
) -> AiKeyService:
    if getattr(current_user, "is_demo", False):
        session = current_user._session
        return DemoAiKeyService(DemoAiReads(db, session, session.client_ip))
    return AiKeyService(db, current_user.id, AiReads(db, current_user.id), http_client)

def get_image_extraction_service(
    extractor: GeminiExtractor = Depends(get_gemini_extractor),
) -> ImageExtractionStrategy:
    return extractor

def get_text_extraction_service(
    extractor: GeminiExtractor = Depends(get_gemini_extractor),
) -> TextExtractionStrategy:
    return extractor

def get_audio_extraction_service(
    extractor: GeminiExtractor = Depends(get_gemini_extractor),
) -> AudioExtractionStrategy:
    return extractor

def get_entry_service(
    image_extraction: ImageExtractionStrategy = Depends(get_image_extraction_service),
    text_extraction: TextExtractionStrategy = Depends(get_text_extraction_service),
    audio_extraction: AudioExtractionStrategy = Depends(get_audio_extraction_service),
    dedup: DuplicateChecker = Depends(get_duplicate_checker),
    defaults: EntryDefaults = Depends(get_entry_defaults),
    current_user: User = Depends(get_current_user),
) -> EntryService:
    # A plain int: the hook runs after DB work, when the ORM user may be expired.
    user_id = current_user.id
    return EntryService(
        image_extraction=image_extraction,
        text_extraction=text_extraction,
        audio_extraction=audio_extraction,
        dedup=dedup,
        defaults=defaults,
        on_saved=lambda: record_cache.invalidate(user_id),
    )


def get_column_mapping_service(
    extractor: GeminiExtractor = Depends(get_gemini_extractor),
    current_user: User = Depends(get_current_user),
) -> ColumnMappingStrategy:
    if getattr(current_user, "is_demo", False):
        return NoOpColumnMappingStrategy()
    return extractor


def get_import_service(
    mapping_strategy: ColumnMappingStrategy = Depends(get_column_mapping_service),
    dedup: DuplicateChecker = Depends(get_duplicate_checker),
    defaults: EntryDefaults = Depends(get_entry_defaults),
    current_user: User = Depends(get_current_user),
) -> ImportService:
    user_id = current_user.id
    return ImportService(
        mapping_strategy=mapping_strategy,
        dedup=dedup,
        defaults=defaults,
        on_saved=lambda: record_cache.invalidate(user_id),
    )
