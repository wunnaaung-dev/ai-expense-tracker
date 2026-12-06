"""The AI reads settings: the free-trial counts and the user's own Gemini key."""
import re
from datetime import datetime, timezone

import httpx
from sqlalchemy import delete
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from constants.ai_reads import KEY_STATUS_ACTIVE, TRIAL_LIMITS
from core.config import settings
from core.crypto import encrypt_ai_key
from models.ai_reads import UserApiKey
from schemas.ai import AiKeyInfo, AiReadCounts, AiStatus
from services.extraction.ai_reads import AiReads
from services.extraction.errors import (
    AiKeyCheckUnavailableError,
    AiKeyFormatError,
    AiKeyRejectedError,
    ConsentRequiredError,
)

GEMINI_MODELS_URL = "https://generativelanguage.googleapis.com/v1beta/models"
KEY_CHECK_TIMEOUT_SECONDS = 5
# Legacy Gemini keys are "AIza" + 35 characters (a little slack either way); AI Studio
# now issues "auth keys" that start with "AQ." instead. Google's check is the real test.
_KEY_SHAPE = re.compile(r"AIza[0-9A-Za-z_\-]{26,56}|AQ\.[0-9A-Za-z_\-.]{20,256}")


async def check_key_with_google(api_key: str, http_client: httpx.AsyncClient) -> None:
    """One cheap call (list one model). The key goes in a header, never in the URL,
    so it can't end up in an access log or an error message."""
    try:
        response = await http_client.get(
            GEMINI_MODELS_URL,
            params={"pageSize": 1},
            headers={"x-goog-api-key": api_key},
            timeout=KEY_CHECK_TIMEOUT_SECONDS,
        )
    except httpx.HTTPError:
        raise AiKeyCheckUnavailableError() from None
    if response.status_code in (400, 401, 403):
        raise AiKeyRejectedError()
    if response.status_code >= 400:
        raise AiKeyCheckUnavailableError()


class AiKeyService:
    def __init__(self, db: AsyncSession, user_id: int, reads: AiReads, http_client: httpx.AsyncClient):
        self.db = db
        self.user_id = user_id
        self.reads = reads
        self.http_client = http_client

    async def status(self) -> AiStatus:
        row = await self.reads.key_row()
        remaining = await self.reads.remaining()
        if row is not None:
            mode = "own_key" if row.status == KEY_STATUS_ACTIVE else "own_key_invalid"
        elif any(remaining.values()):
            mode = "trial"
        else:
            mode = "none"
        return AiStatus(
            limits=AiReadCounts(**TRIAL_LIMITS),
            remaining=AiReadCounts(**remaining),
            mode=mode,
            key=None if row is None else AiKeyInfo(
                last4=row.last4,
                status=row.status,
                created_at=row.created_at,
                last_used_at=row.last_used_at,
            ),
            trial_key_tier=settings.trial_key_tier,
        )

    async def save_key(self, api_key: str, consent: bool) -> AiStatus:
        """Check the key with Google, then store it encrypted; nothing is stored on any failure."""
        if consent is not True:
            raise ConsentRequiredError()
        api_key = api_key.strip()
        if not _KEY_SHAPE.fullmatch(api_key):
            raise AiKeyFormatError()
        await check_key_with_google(api_key, self.http_client)

        ciphertext, version = encrypt_ai_key(api_key)
        now = datetime.now(timezone.utc)
        values = {
            "provider": "gemini",
            "ciphertext": ciphertext,
            "last4": api_key[-4:],
            "key_version": version,
            "status": KEY_STATUS_ACTIVE,
            "created_at": now,
            "updated_at": now,
            "last_used_at": None,
            "last_error_at": None,
            "consent_at": now,
        }
        dialect = postgresql if self.db.bind.dialect.name == "postgresql" else sqlite
        await self.db.execute(
            dialect.insert(UserApiKey)
            .values(user_id=self.user_id, **values)
            .on_conflict_do_update(index_elements=["user_id"], set_=values)
        )
        await self.db.commit()
        return await self.status()

    async def delete_key(self) -> AiStatus:
        """Hard delete. The free reads left before the key was added apply again."""
        await self.db.execute(delete(UserApiKey).where(UserApiKey.user_id == self.user_id))
        await self.db.commit()
        return await self.status()
