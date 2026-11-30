from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status

from core.dependencies import get_entry_service, get_storage_service
from core.security import get_current_user
from schemas.expense import (
    BatchSaveResponse,
    EntryBatchCreate,
    EntryCreate,
    EntrySaveResponse,
    EntryType,
    ExtractMode,
    ExtractResponse,
)
from services.entries.entry_service import EntryService
from services.storage.abstract_storage_strategy import StorageStrategy

router = APIRouter(prefix="/api/v1", tags=["entries"], dependencies=[Depends(get_current_user)])

ALLOWED_AUDIO_TYPES = {"audio/webm", "audio/ogg", "audio/wav", "audio/mp4", "audio/mpeg", "audio/x-m4a"}
# One request keeps one Gemini round per photo: enough for a handful of slips,
# few enough that a burst of uploads can't flood the extractor.
MAX_SLIP_FILES = 10
# Photos arrive as-is from the browser; reject an oversize one before the
# extractor ever sees it. A length check on the bytes — no image library.
MAX_SLIP_IMAGE_BYTES = 2 * 1024 * 1024  # 2 MB


@router.post("/entries/extract", response_model=ExtractResponse)
async def extract_entry(
    type: EntryType = Form(...),
    mode: ExtractMode = Form(...),
    text: Optional[str] = Form(default=None),
    file: List[UploadFile] = File(default=[]),
    duration_seconds: Optional[int] = Form(default=None, ge=0),
    service: EntryService = Depends(get_entry_service),
):
    """Read the input and return a draft for the review screen. Never writes to storage.

    mode=slip accepts repeated `file` parts (one photo each); every other mode
    takes the single `file` part it has always taken.
    """
    if mode == "text":
        if not text or not text.strip():
            raise HTTPException(status_code=400, detail="text is required for mode=text")
        return await service.extract_text(type, text)

    if not file:
        raise HTTPException(status_code=400, detail=f"file is required for mode={mode}")

    if mode == "slip":
        if len(file) > MAX_SLIP_FILES:
            raise HTTPException(
                status_code=400, detail=f"mode=slip accepts at most {MAX_SLIP_FILES} files"
            )
        images = []
        for upload in file:
            content_type = upload.content_type or ""
            if not content_type.startswith("image/"):
                raise HTTPException(status_code=400, detail=f"Unsupported image type: {content_type}")
            data = await upload.read()
            if len(data) > MAX_SLIP_IMAGE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=(
                        f"Image too large: {upload.filename or 'slip'} is over the "
                        f"{MAX_SLIP_IMAGE_BYTES // (1024 * 1024)} MB limit"
                    ),
                )
            images.append((data, content_type, upload.filename or "slip"))
        return await service.extract_slips(type, images)

    if len(file) > 1:
        raise HTTPException(status_code=400, detail=f"mode={mode} accepts exactly one file")
    upload = file[0]
    content_type = upload.content_type or ""
    if content_type not in ALLOWED_AUDIO_TYPES:
        raise HTTPException(status_code=400, detail=f"Unsupported audio type: {content_type}")

    return await service.extract_voice(type, await upload.read(), content_type, duration_seconds)


@router.post("/entries", response_model=EntrySaveResponse, status_code=status.HTTP_201_CREATED)
async def save_entry(
    entry: EntryCreate,
    service: EntryService = Depends(get_entry_service),
    storage: StorageStrategy = Depends(get_storage_service),
):
    """Write the reviewed entry to the user's Google Sheet or Notion database."""
    return await service.save(entry, storage)


@router.post("/entries/batch", response_model=BatchSaveResponse, status_code=status.HTTP_201_CREATED)
async def save_entry_batch(
    payload: EntryBatchCreate,
    service: EntryService = Depends(get_entry_service),
    storage: StorageStrategy = Depends(get_storage_service),
):
    """Write every reviewed draft from one extract in a single storage call."""
    return await service.save_many(payload.entries, storage)
