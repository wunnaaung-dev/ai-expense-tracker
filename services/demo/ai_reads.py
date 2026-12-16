"""Live Gemini quota enforcement for demo sessions.

Each live demo extraction must pass three guards:
1. Per-session per-kind cap (`DEMO_AI_LIMITS`: 3 text, 2 slip, 1 voice) in memory.
2. Per-IP daily total cap (`settings.demo_ip_daily_ai_limit`, Bangkok day) in memory,
   so opening fresh demo sessions never grants extra Gemini calls.
3. Global daily trial kill-switch (`AiTrialDaily` vs `settings.trial_global_daily_cap`),
   shared with real trial users (no user FK).
"""
import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import AsyncIterator, Dict, Optional, Tuple

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from constants.ai_reads import AI_READ_KINDS, DEMO_AI_LIMITS
from core.clock import today
from core.config import settings
from models.ai_reads import AiTrialDaily
from services.demo.store import DemoSession
from services.extraction.ai_reads import ReadLease, ResolvedKey
from services.extraction.errors import ExtractionUnavailableError, TrialExhaustedError, TrialPausedError


@dataclass
class _IpBucket:
    used: int = 0
    reserved: int = 0


class DemoIpQuota:
    """In-memory per-IP daily Gemini counter for demo mode (Bangkok day)."""

    def __init__(self) -> None:
        self._counts: Dict[Tuple[str, date], _IpBucket] = {}

    def _prune(self, current_day: date) -> None:
        stale = [key for key in self._counts if key[1] != current_day]
        for key in stale:
            del self._counts[key]

    @staticmethod
    def _ip_key(client_ip: Optional[str]) -> str:
        return (client_ip or "").strip() or "unknown"

    def remaining(self, client_ip: Optional[str]) -> int:
        day = today()
        self._prune(day)
        bucket = self._counts.get((self._ip_key(client_ip), day))
        taken = (bucket.used + bucket.reserved) if bucket else 0
        return max(0, settings.demo_ip_daily_ai_limit - taken)

    def try_reserve(self, client_ip: Optional[str]) -> bool:
        day = today()
        self._prune(day)
        key = (self._ip_key(client_ip), day)
        bucket = self._counts.setdefault(key, _IpBucket())
        if bucket.used + bucket.reserved >= settings.demo_ip_daily_ai_limit:
            return False
        bucket.reserved += 1
        return True

    def settle(self, client_ip: Optional[str], *, used: bool) -> None:
        day = today()
        key = (self._ip_key(client_ip), day)
        bucket = self._counts.get(key)
        if bucket is None:
            return
        if bucket.reserved > 0:
            bucket.reserved -= 1
        if used:
            bucket.used += 1

    def reset(self) -> None:
        self._counts.clear()


demo_ip_quota = DemoIpQuota()


class DemoAiReads:
    """Drop-in replacement for `AiReads` during a demo session."""

    def __init__(
        self,
        db: AsyncSession,
        session: DemoSession,
        client_ip: Optional[str],
        lock: Optional[asyncio.Lock] = None,
    ):
        self.db = db
        self.session = session
        self.client_ip = client_ip
        # Serializes concurrent AiTrialDaily upserts on this request's AsyncSession.
        self.lock = lock or asyncio.Lock()

    def _insert(self, model):
        dialect = postgresql if self.db.bind.dialect.name == "postgresql" else sqlite
        return dialect.insert(model)

    async def key_row(self):
        return None

    async def remaining(self) -> dict[str, int]:
        ip_left = demo_ip_quota.remaining(self.client_ip)
        return {
            kind: min(
                max(
                    0,
                    DEMO_AI_LIMITS[kind]
                    - (self.session.ai_used.get(kind, 0) + self.session.ai_reserved.get(kind, 0)),
                ),
                ip_left,
            )
            for kind in AI_READ_KINDS
        }

    async def _reserve(self, kind: str) -> ResolvedKey:
        session_taken = self.session.ai_used.get(kind, 0) + self.session.ai_reserved.get(kind, 0)
        if session_taken >= DEMO_AI_LIMITS[kind]:
            raise TrialExhaustedError(kind, await self.remaining())
        if not demo_ip_quota.try_reserve(self.client_ip):
            raise TrialExhaustedError(kind, await self.remaining())
        self.session.ai_reserved[kind] = self.session.ai_reserved.get(kind, 0) + 1

        # Respect the global daily trial kill-switch (AiTrialDaily has no user FK).
        try:
            async with self.lock:
                calls = (
                    await self.db.execute(
                        self._insert(AiTrialDaily)
                        .values(day=today(), calls=1)
                        .on_conflict_do_update(
                            index_elements=["day"],
                            set_={"calls": AiTrialDaily.calls + 1},
                        )
                        .returning(AiTrialDaily.calls)
                    )
                ).scalar_one()
                await self.db.commit()
        except BaseException:
            self._settle_memory(kind, used=False)
            raise

        if calls > settings.trial_global_daily_cap:
            self._settle_memory(kind, used=False)
            raise TrialPausedError()
        return ResolvedKey(settings.gemini_api_key, "trial", kind)

    def _settle_memory(self, kind: str, *, used: bool) -> None:
        if self.session.ai_reserved.get(kind, 0) > 0:
            self.session.ai_reserved[kind] -= 1
        if used:
            self.session.ai_used[kind] = self.session.ai_used.get(kind, 0) + 1
        demo_ip_quota.settle(self.client_ip, used=used)

    async def user_key_failed(self, key: ResolvedKey, exc: ExtractionUnavailableError) -> None:
        return None

    @asynccontextmanager
    async def read(self, kind: str) -> AsyncIterator[ReadLease]:
        lease = ReadLease(await self._reserve(kind))
        try:
            yield lease
        except BaseException:
            self._settle_memory(kind, used=False)
            raise
        self._settle_memory(kind, used=lease.usable)
