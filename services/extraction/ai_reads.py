"""Which Gemini key a read runs on: the user's own key, or one of their free trial reads.

A trial read is reserved before Gemini is called and settled after: a usable
answer commits it (`used += 1`), anything else (no amount, an error) hands it
back. A user key is never counted, and when it fails the read fails; there is
no fallback to the trial.
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import AsyncIterator, Literal, Optional

from sqlalchemy import select, update
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from constants.ai_reads import AI_READ_KINDS, KEY_STATUS_ACTIVE, KEY_STATUS_INVALID, TRIAL_LIMITS
from core.clock import today
from core.config import settings
from core.crypto import decrypt_ai_key
from models.ai_reads import AiTrialDaily, AiTrialUsage, UserApiKey
from services.extraction.errors import (
    AiKeyInvalidError,
    AiKeyRateLimitedError,
    ExtractionUnavailableError,
    TrialExhaustedError,
    TrialPausedError,
)


@dataclass
class ResolvedKey:
    # repr=False: a logged or printed ResolvedKey must never show the key.
    api_key: str = field(repr=False)
    # "app" is the import preview's uncounted use of the app key.
    source: Literal["user", "trial", "app"]
    # The reserved kind when source == "trial".
    kind: Optional[str] = None


@dataclass
class ReadLease:
    key: ResolvedKey
    # Set by the extractor when Gemini found an amount; only then is a trial read used.
    usable: bool = False


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _is_invalid_key(exc: ExtractionUnavailableError) -> bool:
    if exc.status_code in (401, 403):
        return True
    text = f"{exc.reason or ''} {exc}".upper()
    return exc.status_code == 400 and ("API_KEY_INVALID" in text or "API KEY NOT VALID" in text)


def _is_rate_limited(exc: ExtractionUnavailableError) -> bool:
    return exc.status_code == 429 or (exc.reason or "").upper() == "RESOURCE_EXHAUSTED"


class AiReads:
    def __init__(self, db: AsyncSession, user_id: int, lock: Optional[asyncio.Lock] = None):
        self.db = db
        self.user_id = user_id
        # Slip photos run concurrently on one AsyncSession, which can't run two
        # statements at once; the extractor shares this lock with its AiBudget.
        self.lock = lock or asyncio.Lock()

    def _insert(self, model):
        dialect = postgresql if self.db.bind.dialect.name == "postgresql" else sqlite
        return dialect.insert(model)

    # --- reads -------------------------------------------------------------------------

    async def key_row(self) -> Optional[UserApiKey]:
        return (
            await self.db.execute(select(UserApiKey).where(UserApiKey.user_id == self.user_id))
        ).scalar_one_or_none()

    async def remaining(self) -> dict[str, int]:
        """Free reads left per kind; a reservation in flight counts as taken."""
        rows = (
            await self.db.execute(
                select(AiTrialUsage.kind, AiTrialUsage.used, AiTrialUsage.reserved).where(
                    AiTrialUsage.user_id == self.user_id
                )
            )
        ).all()
        taken = {kind: used + reserved for kind, used, reserved in rows}
        return {kind: max(0, TRIAL_LIMITS[kind] - taken.get(kind, 0)) for kind in AI_READ_KINDS}

    # --- resolving a key ---------------------------------------------------------------

    async def resolve(self, kind: str) -> ResolvedKey:
        """The user's key if they saved one, else one reserved trial read of `kind`."""
        async with self.lock:
            user_key = await self._user_key()
            if user_key is not None:
                return user_key
            return await self._reserve(kind)

    async def resolve_for_import(self) -> ResolvedKey:
        """Import preview never uses trial reads: the user's key, else the app key uncounted."""
        async with self.lock:
            user_key = await self._user_key()
        return user_key or ResolvedKey(settings.gemini_api_key, "app")

    async def _user_key(self) -> Optional[ResolvedKey]:
        row = await self.key_row()
        if row is None:
            return None
        if row.status != KEY_STATUS_ACTIVE:
            raise AiKeyInvalidError()
        return ResolvedKey(decrypt_ai_key(row.ciphertext), "user")

    async def _reserve(self, kind: str) -> ResolvedKey:
        await self.db.execute(
            self._insert(AiTrialUsage)
            .values(user_id=self.user_id, kind=kind, used=0, reserved=0, updated_at=_now())
            .on_conflict_do_nothing(index_elements=["user_id", "kind"])
        )
        # One conditional UPDATE: concurrent requests can't both take the last read.
        reserved = (
            await self.db.execute(
                update(AiTrialUsage)
                .where(
                    AiTrialUsage.user_id == self.user_id,
                    AiTrialUsage.kind == kind,
                    AiTrialUsage.used + AiTrialUsage.reserved < TRIAL_LIMITS[kind],
                )
                .values(reserved=AiTrialUsage.reserved + 1)
                .returning(AiTrialUsage.used)
            )
        ).first()
        if reserved is None:
            await self.db.commit()
            raise TrialExhaustedError(kind, await self.remaining())

        calls = (
            await self.db.execute(
                self._insert(AiTrialDaily)
                .values(day=today(), calls=1)
                .on_conflict_do_update(
                    index_elements=["day"], set_={"calls": AiTrialDaily.calls + 1}
                )
                .returning(AiTrialDaily.calls)
            )
        ).scalar_one()
        if calls > settings.trial_global_daily_cap:
            await self._settle(kind, used=False)
            await self.db.commit()
            raise TrialPausedError()
        await self.db.commit()
        return ResolvedKey(settings.gemini_api_key, "trial", kind)

    # --- settling a read ---------------------------------------------------------------

    async def _settle(self, kind: str, used: bool) -> None:
        """reserved -= 1, plus used += 1 for a usable answer. Guarded so it never goes negative."""
        values = {"reserved": AiTrialUsage.reserved - 1}
        if used:
            values["used"] = AiTrialUsage.used + 1
        await self.db.execute(
            update(AiTrialUsage)
            .where(
                AiTrialUsage.user_id == self.user_id,
                AiTrialUsage.kind == kind,
                AiTrialUsage.reserved > 0,
            )
            .values(**values)
        )

    async def _finish(self, key: ResolvedKey, usable: bool) -> None:
        async with self.lock:
            if key.source == "trial":
                await self._settle(key.kind, used=usable)
            elif key.source == "user" and usable:
                await self.db.execute(
                    update(UserApiKey)
                    .where(UserApiKey.user_id == self.user_id)
                    .values(last_used_at=_now())
                )
            else:
                return
            await self.db.commit()

    async def _mark_invalid(self) -> None:
        async with self.lock:
            await self.db.execute(
                update(UserApiKey)
                .where(UserApiKey.user_id == self.user_id)
                .values(status=KEY_STATUS_INVALID, last_error_at=_now())
            )
            await self.db.commit()

    async def user_key_failed(self, key: ResolvedKey, exc: ExtractionUnavailableError) -> None:
        """Turn a Gemini error on the user's own key into its typed error; others pass through."""
        if key.source != "user":
            return
        if _is_invalid_key(exc):
            await self._mark_invalid()
            raise AiKeyInvalidError() from exc
        if _is_rate_limited(exc):
            raise AiKeyRateLimitedError(exc.retry_after) from exc

    @asynccontextmanager
    async def read(self, kind: str) -> AsyncIterator[ReadLease]:
        """One read of `kind`: resolve its key, then commit or refund once Gemini answered."""
        lease = ReadLease(await self.resolve(kind))
        try:
            yield lease
        except ExtractionUnavailableError as exc:
            await self._finish(lease.key, usable=False)
            await self.user_key_failed(lease.key, exc)
            raise
        except BaseException:
            await self._finish(lease.key, usable=False)
            raise
        await self._finish(lease.key, usable=lease.usable)


async def reset_reservations(db: AsyncSession) -> None:
    """Hand back reads held by requests that died with the process (run once at startup).

    Render runs one worker, so at startup no request can be holding one.
    """
    await db.execute(update(AiTrialUsage).where(AiTrialUsage.reserved > 0).values(reserved=0))
    await db.commit()
