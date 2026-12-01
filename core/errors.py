import logging
import math

from fastapi import FastAPI, Request, status
from fastapi.responses import JSONResponse

from services.entries.errors import DuplicateEntryError, FileTooLargeError, TextTooLongError
from core.rate_limit import TooManyRequestsError
from services.extraction.errors import AiQuotaExceededError, ExtractionUnavailableError
from services.google_sheets.errors import (
    SpreadsheetMissingError,
)
from services.importer.errors import (
    ImportDuplicateRowError,
    ImportInvalidMappingError,
    ImportNoHeaderError,
    ImportParseError,
    ImportTooLargeError,
    ImportTooManyRowsError,
    ImportUnsupportedFormatError,
)
from services.storage.errors import (
    RecordNotFoundError,
    StorageIsDefaultError,
    StorageNotReadyError,
    StoragePermissionError,
    StorageSchemaBrokenError,
    StorageRateLimitedError,
    StorageReadError,
    StorageWriteError,
    StorageWriteUncertainError,
)

logger = logging.getLogger(__name__)


def _error(status_code: int, code: str, **extra) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"code": code, **extra})


def register_exception_handlers(app: FastAPI) -> None:
    """Map storage and extraction domain errors to the typed bodies the frontend switches on."""

    @app.exception_handler(ExtractionUnavailableError)
    async def extraction_unavailable(request: Request, exc: ExtractionUnavailableError):
        # Nothing was extracted or saved; the frontend keeps the input and offers Retry.
        return _error(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "extraction_unavailable",
            retryable=exc.retryable,
            message=str(exc),
        )

    @app.exception_handler(TooManyRequestsError)
    async def too_many_requests(request: Request, exc: TooManyRequestsError):
        # Our own per-user limit; distinct from 503 rate_limited (the storage provider throttling).
        return JSONResponse(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            content={"code": "too_many_requests", "retry_after": exc.retry_after},
            headers={"Retry-After": str(exc.retry_after)},
        )

    @app.exception_handler(AiQuotaExceededError)
    async def ai_quota_exceeded(request: Request, exc: AiQuotaExceededError):
        return _error(
            status.HTTP_429_TOO_MANY_REQUESTS, "ai_quota_exceeded",
            limit=exc.limit, resets_at=exc.resets_at.isoformat(),
        )

    @app.exception_handler(StorageWriteError)
    async def storage_write_failed(request: Request, exc: StorageWriteError):
        # Nothing is kept server-side: the frontend keeps the draft and offers Retry.
        return _error(status.HTTP_502_BAD_GATEWAY, "storage_write_failed", message=str(exc))

    @app.exception_handler(DuplicateEntryError)
    async def duplicate_entry(request: Request, exc: DuplicateEntryError):
        # The slip was saved since extract (e.g. from another tab); nothing was written.
        return _error(status.HTTP_409_CONFLICT, "duplicate_entry")

    @app.exception_handler(FileTooLargeError)
    async def file_too_large(request: Request, exc: FileTooLargeError):
        return _error(
            status.HTTP_413_CONTENT_TOO_LARGE, "file_too_large",
            max_bytes=exc.max_bytes, filename=exc.filename,
        )

    @app.exception_handler(TextTooLongError)
    async def text_too_long(request: Request, exc: TextTooLongError):
        return _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "text_too_long", max=exc.max)

    @app.exception_handler(StorageNotReadyError)
    async def storage_not_ready(request: Request, exc: StorageNotReadyError):
        return _error(status.HTTP_409_CONFLICT, "storage_not_ready", status=exc.status)

    @app.exception_handler(StorageIsDefaultError)
    async def storage_is_default(request: Request, exc: StorageIsDefaultError):
        # Nothing was disconnected; the frontend asks the user to switch the default first.
        return _error(status.HTTP_409_CONFLICT, "storage_is_default", provider=exc.provider)

    @app.exception_handler(StorageSchemaBrokenError)
    async def schema_broken(request: Request, exc: StorageSchemaBrokenError):
        # Sheets (SheetSchemaBrokenError is a subclass) and Notion alike.
        return _error(status.HTTP_409_CONFLICT, "schema_broken", missing=exc.missing)

    @app.exception_handler(SpreadsheetMissingError)
    async def storage_missing(request: Request, exc: SpreadsheetMissingError):
        return _error(status.HTTP_409_CONFLICT, "storage_missing")

    @app.exception_handler(StoragePermissionError)
    async def needs_permission(request: Request, exc: StoragePermissionError):
        # `provider` says which one to reconnect (Google's GooglePermissionError is a subclass).
        return _error(status.HTTP_403_FORBIDDEN, "needs_permission", provider=exc.provider or None)

    @app.exception_handler(StorageReadError)
    async def storage_read_failed(request: Request, exc: StorageReadError):
        # A 5xx, timeout or network failure while reading: nothing changed, retry.
        return _error(status.HTTP_503_SERVICE_UNAVAILABLE, "storage_read_failed", message=str(exc))

    @app.exception_handler(StorageWriteUncertainError)
    async def storage_write_uncertain(request: Request, exc: StorageWriteUncertainError):
        # No clear answer to a write: it may have landed, so the client refreshes before retrying.
        return _error(status.HTTP_503_SERVICE_UNAVAILABLE, "storage_write_uncertain", message=str(exc))

    @app.exception_handler(StorageRateLimitedError)
    async def storage_rate_limited(request: Request, exc: StorageRateLimitedError):
        # Any storage call that was rate-limited (the summary read after one retry).
        retry_after = None
        headers = {}
        if exc.retry_after is not None:
            retry_after = max(1, math.ceil(exc.retry_after))
            headers["Retry-After"] = str(retry_after)
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content={"code": "rate_limited", "retry_after": retry_after},
            headers=headers,
        )

    @app.exception_handler(RecordNotFoundError)
    async def record_not_found(request: Request, exc: RecordNotFoundError):
        return _error(status.HTTP_404_NOT_FOUND, "record_not_found")

    # --- spreadsheet import --------------------------------------------------------

    @app.exception_handler(ImportParseError)
    async def import_unreadable(request: Request, exc: ImportParseError):
        # The upload itself is broken; the frontend keeps the file and offers Retry.
        return _error(status.HTTP_400_BAD_REQUEST, "import_unreadable", message=str(exc))

    @app.exception_handler(ImportUnsupportedFormatError)
    async def import_unsupported_format(request: Request, exc: ImportUnsupportedFormatError):
        return _error(status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, "import_unsupported_format")

    @app.exception_handler(ImportTooLargeError)
    async def import_too_large(request: Request, exc: ImportTooLargeError):
        return _error(status.HTTP_413_CONTENT_TOO_LARGE, "import_too_large", max=exc.max)

    @app.exception_handler(ImportTooManyRowsError)
    async def import_too_many_rows(request: Request, exc: ImportTooManyRowsError):
        return _error(status.HTTP_413_CONTENT_TOO_LARGE, "import_too_many_rows", max=exc.max)

    @app.exception_handler(ImportNoHeaderError)
    async def import_no_header(request: Request, exc: ImportNoHeaderError):
        return _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "import_no_header")

    @app.exception_handler(ImportInvalidMappingError)
    async def import_invalid_mapping(request: Request, exc: ImportInvalidMappingError):
        return _error(
            status.HTTP_422_UNPROCESSABLE_ENTITY, "import_invalid_mapping", message=str(exc)
        )

    @app.exception_handler(ImportDuplicateRowError)
    async def import_duplicate_row(request: Request, exc: ImportDuplicateRowError):
        # The same row twice in one chunk would claim against itself; nothing was written.
        return _error(status.HTTP_422_UNPROCESSABLE_ENTITY, "import_duplicate_row")


async def internal_error_middleware(request: Request, call_next):
    """Any exception no handler took becomes `500 {"code": "internal_error"}`.

    A middleware rather than `exception_handler(Exception)`: that handler runs in
    Starlette's outermost ServerErrorMiddleware, outside CORS, so the browser
    would see a CORS failure instead of this body. Added before CORSMiddleware
    in main.py, it sits inside it. Details go to the log, never to the client.
    """
    try:
        return await call_next(request)
    except Exception:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path)
        return _error(status.HTTP_500_INTERNAL_SERVER_ERROR, "internal_error")
