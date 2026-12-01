"""The daily Gemini cap: calls per user per Bangkok day, counted in Postgres.

In the database rather than memory because deploys and free-tier spin-down
restart the process, which would reset an in-memory daily counter.
"""
import asyncio
from datetime import datetime, time, timedelta

from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.ext.asyncio import AsyncSession

from core.clock import BANGKOK, today
from models.ai_usage import AiUsage
from services.extraction.errors import AiQuotaExceededError


class AiBudget:
    def __init__(self, db: AsyncSession, user_id: int, limit: int, lock: asyncio.Lock | None = None):
        self.db = db
        self.user_id = user_id
        self.limit = limit
        # extract_slips runs several Gemini calls at once, and one AsyncSession
        # can't run two statements concurrently: count them one at a time (the
        # lock is shared with AiReads, which uses the same session).
        self._lock = lock or asyncio.Lock()

    async def consume(self) -> None:
        """Count one Gemini call, or raise AiQuotaExceededError once today's cap is used up.

        One atomic upsert (`ON CONFLICT DO UPDATE SET calls = calls + 1 RETURNING
        calls`), so concurrent requests can't both take the last call.
        """
        day = today()
        dialect = postgresql if self.db.bind.dialect.name == "postgresql" else sqlite
        statement = (
            dialect.insert(AiUsage)
            .values(user_id=self.user_id, day=day, calls=1)
            .on_conflict_do_update(
                index_elements=["user_id", "day"],
                set_={"calls": AiUsage.calls + 1},
            )
            .returning(AiUsage.calls)
        )
        async with self._lock:
            calls = (await self.db.execute(statement)).scalar_one()
            await self.db.commit()
        if calls > self.limit:
            raise AiQuotaExceededError(self.limit, _next_midnight(day))


def _next_midnight(day) -> datetime:
    return datetime.combine(day + timedelta(days=1), time(0), tzinfo=BANGKOK)
