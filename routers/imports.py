import json
from typing import Optional

from fastapi import APIRouter, Depends, File, Form, UploadFile, status
from pydantic import ValidationError

from core.dependencies import get_import_service, get_storage_service
from core.rate_limit import rate_limit
from core.security import get_current_user
from schemas.imports import (
    ImportCommitRequest,
    ImportCommitResponse,
    ImportMapping,
    ImportPreviewResponse,
)
from services.importer.errors import (
    ImportInvalidMappingError,
    ImportTooLargeError,
    ImportUnsupportedFormatError,
)
from services.importer.import_service import ImportService
from services.importer.parser import extension_of
from services.storage.abstract_storage_strategy import StorageStrategy

router = APIRouter(prefix="/api/v1", tags=["import"], dependencies=[Depends(get_current_user)])

# Upload guard: bigger than this never reaches the parser (413 import_too_large).
MAX_IMPORT_BYTES = 5 * 1024 * 1024
# `.xls` is deliberately absent: there is no xlrd here to read it (415).
ALLOWED_EXTENSIONS = (".xlsx", ".csv")


def _mapping_from(raw: Optional[str]) -> ImportMapping:
    """The client's mapping JSON, or the all-auto default.

    A malformed mapping is the client's mistake and becomes 422
    `import_invalid_mapping` — never a 500 from a parse error escaping the body.
    """
    if not raw or not raw.strip():
        return ImportMapping()
    try:
        return ImportMapping.model_validate(json.loads(raw))
    except (json.JSONDecodeError, ValidationError) as exc:
        raise ImportInvalidMappingError(f"mapping is not valid: {exc}") from exc


@router.post(
    "/import/preview",
    response_model=ImportPreviewResponse,
    dependencies=[Depends(rate_limit("import_preview"))],
)
async def preview_import(
    file: UploadFile = File(...),
    mapping: Optional[str] = Form(default=None),
    service: ImportService = Depends(get_import_service),
    # Resolved (and 409s) before the handler runs, so a user whose storage
    # isn't ready never spends a Gemini call on a preview they can't commit.
    _storage: StorageStrategy = Depends(get_storage_service),
):
    """Parse, map and validate an uploaded sheet.

    Stateless: changing the mapping means re-uploading the same file with the
    edited `mapping` form field.
    """
    extension = extension_of(file.filename or "")
    if extension not in ALLOWED_EXTENSIONS:
        # +1 byte past the limit, so a huge upload is never fully buffered.
        raise ImportUnsupportedFormatError(extension)
    data = await file.read(MAX_IMPORT_BYTES + 1)
    if len(data) > MAX_IMPORT_BYTES:
        raise ImportTooLargeError(MAX_IMPORT_BYTES)
    return await service.preview(data, file.filename or "upload", _mapping_from(mapping))


@router.post("/import/commit", response_model=ImportCommitResponse, status_code=status.HTTP_201_CREATED)
async def commit_import(
    payload: ImportCommitRequest,
    service: ImportService = Depends(get_import_service),
    storage: StorageStrategy = Depends(get_storage_service),
):
    """Write one reviewed chunk (1–100 rows); the client sends the next one after this returns."""
    return await service.commit(payload.entries, storage)
