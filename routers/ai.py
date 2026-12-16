from fastapi import APIRouter, Depends

from core.dependencies import get_ai_key_service
from core.security import get_current_user, require_real_user
from schemas.ai import AiKeyIn, AiStatus
from services.extraction.ai_key_service import AiKeyService

router = APIRouter(prefix="/api/v1/ai", tags=["ai"], dependencies=[Depends(get_current_user)])


@router.get("/status", response_model=AiStatus)
async def ai_status(service: AiKeyService = Depends(get_ai_key_service)):
    """Free reads left per kind, and the user's own Gemini key (last 4 only)."""
    return await service.status()


@router.put("/key", response_model=AiStatus, dependencies=[Depends(require_real_user)])
async def save_ai_key(body: AiKeyIn, service: AiKeyService = Depends(get_ai_key_service)):
    """Check the key with Google and store it encrypted. The body is never logged."""
    return await service.save_key(body.api_key.get_secret_value(), body.consent)


@router.delete("/key", response_model=AiStatus, dependencies=[Depends(require_real_user)])
async def delete_ai_key(service: AiKeyService = Depends(get_ai_key_service)):
    """Delete the key; the free reads left before it was added apply again."""
    return await service.delete_key()
