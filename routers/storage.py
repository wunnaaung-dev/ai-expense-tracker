from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from notion_client import APIResponseError

from constants.storage_status import STATUS_FAILED, STATUS_NEEDS_PERMISSION, STATUS_PROVISIONING
from core.dependencies import (
    get_notion_provisioning_service,
    get_sheets_provisioning_service,
    get_repairable_storage,
    get_storage_config_service,
)
from core.security import get_current_user, require_real_user
from models.users import User
from schemas.storage import (
    NotionConnectRequest,
    NotionPage,
    NotionSetupRequest,
    StorageProvidersResponse,
    StorageStatusResponse,
    StorageSwitchRequest,
    StorageSwitchResponse,
)
from services.google_sheets.storage import GoogleSheetsStorage
from services.google_sheets.provisioning import SheetsProvisioningService
from services.notion.notion_storage_service import (
    NoSharedNotionPageError,
    NotionStorageService,
    is_invalid_token_error,
)
from services.notion.provisioning import NotionProvisioningService
from services.storage import record_cache
from services.storage.storage_config_service import (
    InvalidNotionTokenError,
    NotionSetupError,
    StorageConfigService,
)

router = APIRouter(prefix="/api/v1", tags=["storage"], dependencies=[Depends(get_current_user)])

_PROVISION_ERRORS = {
    STATUS_PROVISIONING: (status.HTTP_409_CONFLICT, "provisioning_in_progress"),
    STATUS_NEEDS_PERMISSION: (status.HTTP_403_FORBIDDEN, "needs_permission"),
    STATUS_FAILED: (status.HTTP_502_BAD_GATEWAY, "provisioning_failed"),
}


@router.get("/storage/providers", response_model=StorageProvidersResponse)
async def list_storage_providers(
    current_user: User = Depends(get_current_user),
    service: StorageConfigService = Depends(get_storage_config_service),
):
    # Both providers and the default in one call; /storage and /storage/status are deprecated.
    return await service.list_providers(current_user)


@router.get("/storage", response_model=StorageStatusResponse, deprecated=True)
async def get_storage_status(
    current_user: User = Depends(require_real_user),
    service: StorageConfigService = Depends(get_storage_config_service),
):
    return await service.get_status(current_user.id)


@router.put("/storage/default", response_model=StorageSwitchResponse)
async def switch_default_storage(
    body: StorageSwitchRequest,
    current_user: User = Depends(require_real_user),
    service: StorageConfigService = Depends(get_storage_config_service),
):
    # Only to a provider whose storage is ready (else 409 storage_not_ready); nothing is copied.
    return await service.set_default_provider(current_user, body.provider)


@router.put("/storage/notion", response_model=StorageStatusResponse)
async def connect_notion(
    body: NotionConnectRequest,
    current_user: User = Depends(require_real_user),
    service: StorageConfigService = Depends(get_storage_config_service),
):
    # The token is checked, then the database is reused or created like the OAuth setup.
    try:
        result = await service.connect_notion(current_user.id, body.token)
    except InvalidNotionTokenError:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid Notion token",
        )
    except NoSharedNotionPageError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    except NotionSetupError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        )
    if result in _PROVISION_ERRORS:
        status_code, code = _PROVISION_ERRORS[result]
        return JSONResponse(status_code=status_code, content={"code": code, "status": result})
    return await service.get_status(current_user.id)


@router.get("/storage/notion/pages", response_model=list[NotionPage])
async def list_notion_pages(
    current_user: User = Depends(require_real_user),
    service: NotionProvisioningService = Depends(get_notion_provisioning_service),
):
    # Where setup can create the database; empty means the user shared no page at login.
    try:
        return await service.list_pages(current_user.id)
    except APIResponseError as exc:
        if is_invalid_token_error(exc):
            return JSONResponse(
                status_code=status.HTTP_403_FORBIDDEN,
                content={"code": "needs_permission", "status": STATUS_NEEDS_PERMISSION},
            )
        raise


@router.post("/storage/notion/setup", response_model=StorageStatusResponse)
async def setup_notion_storage(
    body: NotionSetupRequest,
    current_user: User = Depends(require_real_user),
    service: NotionProvisioningService = Depends(get_notion_provisioning_service),
    config_service: StorageConfigService = Depends(get_storage_config_service),
):
    # Creates the expense database once the user confirms (also "Retry" after a failure).
    result = await service.ensure_database(current_user.id, body.parent_page_id)
    if result in _PROVISION_ERRORS:
        status_code, code = _PROVISION_ERRORS[result]
        return JSONResponse(status_code=status_code, content={"code": code, "status": result})
    return await config_service.get_status(current_user.id)


@router.delete("/storage/notion", status_code=status.HTTP_204_NO_CONTENT)
async def disconnect_notion(
    current_user: User = Depends(require_real_user),
    service: StorageConfigService = Depends(get_storage_config_service),
):
    # 409 storage_is_default while Notion is the default (core/errors.py).
    await service.disconnect_notion(current_user)


@router.get("/storage/status", response_model=StorageStatusResponse, deprecated=True)
async def get_sheets_storage_status(
    current_user: User = Depends(require_real_user),
    service: SheetsProvisioningService = Depends(get_sheets_provisioning_service),
):
    return await service.get_status(current_user.id)


@router.post("/storage/provision", response_model=StorageStatusResponse)
async def provision_sheets_storage(
    current_user: User = Depends(require_real_user),
    service: SheetsProvisioningService = Depends(get_sheets_provisioning_service),
):
    # Also the "Re-create" action for failed or missing spreadsheets.
    result = await service.ensure_spreadsheet(current_user.id)
    if result in _PROVISION_ERRORS:
        status_code, code = _PROVISION_ERRORS[result]
        return JSONResponse(status_code=status_code, content={"code": code, "status": result})
    return await service.get_status(current_user.id)


@router.post("/storage/repair", response_model=StorageStatusResponse)
async def repair_storage(
    current_user: User = Depends(require_real_user),
    storage: GoogleSheetsStorage | NotionStorageService = Depends(get_repairable_storage),
    service: SheetsProvisioningService = Depends(get_sheets_provisioning_service),
    config_service: StorageConfigService = Depends(get_storage_config_service),
):
    # The default provider's storage. Sheets re-adds missing required columns (or
    # the tab); Notion re-creates missing required properties. Errors map via core/errors.py.
    await storage.repair()
    # Re-added columns/properties change what every reader sees; the cached
    # records are keyed by (provider, target_id), which repair never changes.
    record_cache.invalidate(current_user.id)
    if isinstance(storage, NotionStorageService):
        return await config_service.get_status(current_user.id)
    return await service.get_status(current_user.id)
