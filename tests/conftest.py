import os

from cryptography.fernet import Fernet

# Tests never read the developer's .env values for these: set them before any app import.
os.environ["GOOGLE_CLIENT_ID"] = "test-client-id"
os.environ["GOOGLE_CLIENT_SECRET"] = "test-client-secret"
# 32+ characters: Settings requires that length so a weak secret can't ship.
os.environ["JWT_SECRET"] = "test-jwt-secret-0123456789-0123456789"
os.environ["SESSION_SECRET"] = "test-session-secret-0123456789-01234"
os.environ["CREDENTIALS_ENCRYPTION_KEY"] = Fernet.generate_key().decode()
os.environ["DATABASE_URL"] = "postgresql://test:test@localhost:5432/test"
os.environ["FRONTEND_URL"] = "http://frontend.test"
# Loops of extract calls must never trip the daily AI cap; its own tests pass a small limit.
os.environ["AI_DAILY_CALL_LIMIT"] = "100000"

import pytest  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

from models import Base  # noqa: E402


@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield async_sessionmaker(engine, expire_on_commit=False)
    await engine.dispose()


@pytest.fixture
async def db(session_factory):
    async with session_factory() as session:
        yield session


@pytest.fixture(autouse=True)
def clear_record_cache():
    """Every test starts with an empty record cache.

    The list, insights and dashboard endpoints all key it by user id, which several
    test files reuse, so a leftover entry would leak across tests.
    """
    from services.storage import record_cache

    record_cache.clear()
    yield
    record_cache.clear()


@pytest.fixture(autouse=True)
def clear_notion_schema_cache():
    """The Notion property cache is per process and keyed by database id, which tests reuse."""
    from services.notion.notion_storage_service import _properties_cache

    _properties_cache.clear()
    yield
    _properties_cache.clear()


@pytest.fixture(autouse=True)
def reset_rate_limits():
    """The per-user limiter is per process and tests reuse user ids: start every test empty."""
    from core.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()


@pytest.fixture(autouse=True)
def reset_demo_state():
    """Clear in-memory demo sessions and per-IP AI demo quotas between tests."""
    from services.demo.ai_reads import demo_ip_quota
    from services.demo.store import demo_store

    demo_store.clear()
    demo_ip_quota.reset()
    yield
    demo_store.clear()
    demo_ip_quota.reset()


@pytest.fixture
def eager_refresh(monkeypatch):
    """For tests of the re-read itself: refresh=true right after a read still re-reads."""
    from datetime import timedelta

    from services.storage import record_cache

    monkeypatch.setattr(record_cache, "REFRESH_MIN_AGE", timedelta(0))
