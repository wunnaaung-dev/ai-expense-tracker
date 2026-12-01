from fastapi import APIRouter, Depends, status

from core.dependencies import get_entry_service, get_storage_service, get_storage_tag
from core.security import get_current_user
from models.users import User
from routers.expense import _ListParams, _list
from schemas.expense import EntryPage, EntrySaveResponse, EntryUpdate
from services.entries.entry_service import EntryService
from services.storage.abstract_storage_strategy import StorageStrategy
from services.storage.record_cache import StorageTag

router = APIRouter(prefix="/api/v1", tags=["income"], dependencies=[Depends(get_current_user)])


@router.get("/income", response_model=EntryPage)
async def get_all_income(
    params: _ListParams = Depends(),
    storage: StorageStrategy = Depends(get_storage_service),
    current_user: User = Depends(get_current_user),
    tag: StorageTag = Depends(get_storage_tag),
):
    return await _list(params, storage, current_user, tag, "income")


@router.patch("/income/{record_id}", response_model=EntrySaveResponse)
async def update_income(
    record_id: str,
    patch: EntryUpdate,
    service: EntryService = Depends(get_entry_service),
    storage: StorageStrategy = Depends(get_storage_service),
):
    """Change only the fields sent; returns the entry as it now stands."""
    return await service.update(record_id, patch, storage, "income")


@router.delete("/income/{record_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_income(
    record_id: str,
    service: EntryService = Depends(get_entry_service),
    storage: StorageStrategy = Depends(get_storage_service),
):
    """Remove the income from the user's Google Sheet or Notion database."""
    await service.delete(record_id, storage, "income")
