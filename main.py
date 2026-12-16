import logging

# uvicorn only configures its own loggers; without this, INFO logs from app
# modules (cache hits/misses, entry service, ...) never reach the terminal.
logging.basicConfig(level=logging.INFO)

from contextlib import asynccontextmanager

from core.redaction import install_redaction

# Gemini errors can echo a key: every handler strips them (uvicorn's again at startup).
install_redaction()

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.openapi.utils import get_openapi
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from core.body_limit import BodyLimitMiddleware
from core.config import settings
from core.db import AsyncSessionLocal

from core.errors import internal_error_middleware, register_exception_handlers
from routers import ai, auth, dashboard, demo, entries, export, expense, health, imports, insights, income, storage
from routers import settings as settings_router
from services.extraction.ai_reads import reset_reservations

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # After uvicorn has set up its own handlers, so they get the filter too.
    install_redaction()
    try:
        async with AsyncSessionLocal() as db:
            await reset_reservations(db)
    except Exception:
        # A trial read stuck as reserved only costs that user one read; never block startup.
        logger.exception("Could not reset leftover AI trial reservations")
    yield


app = FastAPI(lifespan=lifespan)

_cors_kwargs: dict = {
    "allow_origins": settings.cors_origins,
    "allow_credentials": True,
    "allow_methods": ["*"],
    "allow_headers": ["*"],
    "allow_origin_regex": settings.allowed_origin_regex or None,
}

# Added first so it sits inside CORS: an unhandled 500 still carries CORS headers.
app.add_middleware(BaseHTTPMiddleware, dispatch=internal_error_middleware)
# Inside CORS too, so a 413 request_too_large is readable by the browser.
app.add_middleware(BodyLimitMiddleware)
app.add_middleware(CORSMiddleware, **_cors_kwargs)

app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    https_only=settings.secure_cookies,
)

app.include_router(health.router)

# Alias so health checks work with or without the /api prefix.
app.add_api_route("/health", health.health_check, methods=["GET"])
app.include_router(expense.router)
app.include_router(income.router)
app.include_router(entries.router)
app.include_router(imports.router)
app.include_router(export.router)
app.include_router(insights.router)
app.include_router(dashboard.router)
app.include_router(storage.router)
app.include_router(settings_router.router)
app.include_router(ai.router)
app.include_router(demo.router)
app.include_router(auth.router)
app.include_router(auth.v1_router)

register_exception_handlers(app)

@app.get("/")
async def root():
    return {"status": "ok"}


def custom_openapi():
    if app.openapi_schema:
        return app.openapi_schema

    schema = get_openapi(title=app.title, version=app.version, routes=app.routes)

    # Workaround for FastAPI 0.129.1+ generating contentMediaType instead of
    # format: binary for UploadFile, which breaks the Swagger UI file picker.
    # See: https://github.com/fastapi/fastapi/discussions/14975
    for component in schema.get("components", {}).get("schemas", {}).values():
        for prop in component.get("properties", {}).values():
            if prop.get("contentMediaType") == "application/octet-stream":
                del prop["contentMediaType"]
                prop["format"] = "binary"
            items = prop.get("items", {})
            if items.get("contentMediaType") == "application/octet-stream":
                del items["contentMediaType"]
                items["format"] = "binary"

    app.openapi_schema = schema
    return app.openapi_schema


app.openapi = custom_openapi