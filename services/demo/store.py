"""In-memory store of active demo sessions.

Each visitor gets an isolated sandbox with a synthetic negative `user_id`
(`-1, -2, ...`) so it can never collide with real Postgres users in shared
in-memory structures (`record_cache`, `core/rate_limit.limiter`). No Postgres
rows are created for demo visitors.
"""
import asyncio
import uuid
from collections import OrderedDict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

from constants.ai_reads import AI_READ_KINDS
from constants.currencies import DEFAULT_CURRENCY
from constants.payment_channels import DEFAULT_PAYMENT_CHANNEL
from constants.storage_providers import DEMO_PROVIDER
from core.config import settings
from schemas.expense import Currency, ExpenseData
from services.auth.client_info import ClientInfo, describe_device, mask_ip
from services.demo.seed import build_seed_records
from services.storage import record_cache


@dataclass
class DemoUser:
    """In-memory stand-in for `models.users.User` during a demo session."""

    id: int
    demo_id: str
    default_currency: Currency
    created_at: datetime
    expires_at: datetime
    is_demo: bool = True
    email: Optional[str] = None
    name: str = "Demo User"
    avatar_url: Optional[str] = None
    default_storage_provider: str = DEMO_PROVIDER
    default_payment_channel: str = DEFAULT_PAYMENT_CHANNEL
    week_start: str = "monday"
    google_sub: Optional[str] = None
    notion_user_id: Optional[str] = None
    _session: Optional["DemoSession"] = field(default=None, repr=False, compare=False)


@dataclass
class DemoSession:
    """Isolated state for one demo visitor."""

    user: DemoUser
    device: str
    device_kind: str
    ip_masked: Optional[str]
    last_seen_at: datetime
    client_ip: Optional[str] = None
    # record_id -> (insertion_seq, ExpenseData)
    records: Dict[str, Tuple[int, ExpenseData]] = field(default_factory=dict)
    seq: int = 0
    dedup_hashes: set[str] = field(default_factory=set)
    dedup_pending: Dict[str, str] = field(default_factory=dict)
    ai_used: Dict[str, int] = field(default_factory=lambda: {k: 0 for k in AI_READ_KINDS})
    ai_reserved: Dict[str, int] = field(default_factory=lambda: {k: 0 for k in AI_READ_KINDS})
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _seed_into(session: DemoSession, currency: Currency) -> None:
    session.records.clear()
    session.seq = 0
    for record in build_seed_records(currency):
        session.seq += 1
        session.records[record.id] = (session.seq, record)


class DemoStore:
    """Bounded, fixed-TTL in-memory registry of active demo sessions."""

    def __init__(self) -> None:
        self._sessions: "OrderedDict[str, DemoSession]" = OrderedDict()
        self._next_user_id: int = -1

    def _prune_expired(self, now: datetime) -> None:
        expired = [
            demo_id
            for demo_id, session in self._sessions.items()
            if session.user.expires_at <= now
        ]
        for demo_id in expired:
            session = self._sessions.pop(demo_id, None)
            if session is not None:
                record_cache.invalidate(session.user.id)

    def create(
        self,
        default_currency: Currency = DEFAULT_CURRENCY,
        client: Optional[ClientInfo] = None,
    ) -> DemoSession:
        now = _now()
        self._prune_expired(now)

        # Bound total memory: evict oldest sessions when at capacity.
        while len(self._sessions) >= settings.demo_max_sessions:
            _, evicted = self._sessions.popitem(last=False)
            record_cache.invalidate(evicted.user.id)

        demo_id = uuid.uuid4().hex
        user_id = self._next_user_id
        self._next_user_id -= 1

        expires_at = now + timedelta(seconds=settings.demo_session_ttl_seconds)
        device, device_kind = describe_device(client.user_agent if client else None)
        user = DemoUser(
            id=user_id,
            demo_id=demo_id,
            default_currency=default_currency,
            created_at=now,
            expires_at=expires_at,
        )
        session = DemoSession(
            user=user,
            device=device,
            device_kind=device_kind,
            ip_masked=mask_ip(client.ip if client else None),
            last_seen_at=now,
            client_ip=client.ip if client else None,
        )
        user._session = session
        _seed_into(session, default_currency)
        self._sessions[demo_id] = session
        return session

    def get(self, demo_id: str) -> Optional[DemoSession]:
        session = self._sessions.get(demo_id)
        if session is None:
            return None
        if session.user.expires_at <= _now():
            self._sessions.pop(demo_id, None)
            record_cache.invalidate(session.user.id)
            return None
        return session

    async def reset(self, session: DemoSession) -> None:
        """Restore seeded records and clear dedup; intentionally preserves AI quota counts."""
        async with session.lock:
            _seed_into(session, session.user.default_currency)
            session.dedup_hashes.clear()
            session.dedup_pending.clear()
        record_cache.invalidate(session.user.id)

    def revoke(self, demo_id: str) -> Optional[DemoSession]:
        session = self._sessions.pop(demo_id, None)
        if session is not None:
            record_cache.invalidate(session.user.id)
        return session

    def clear(self) -> None:
        for session in self._sessions.values():
            record_cache.invalidate(session.user.id)
        self._sessions.clear()
        self._next_user_id = -1


demo_store = DemoStore()
