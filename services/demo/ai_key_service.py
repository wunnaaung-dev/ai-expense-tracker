"""Demo-mode AI status service (exposes demo live quotas; blocks BYOK key writes)."""
from constants.ai_reads import DEMO_AI_LIMITS
from core.config import settings
from schemas.ai import AiReadCounts, AiStatus
from services.demo.ai_reads import DemoAiReads
from services.demo.errors import DemoRestrictedError


class DemoAiKeyService:
    """Drop-in replacement for `AiKeyService` during a demo session."""

    def __init__(self, reads: DemoAiReads):
        self.reads = reads

    async def status(self) -> AiStatus:
        remaining = await self.reads.remaining()
        mode = "trial" if any(remaining.values()) else "none"
        return AiStatus(
            limits=AiReadCounts(**DEMO_AI_LIMITS),
            remaining=AiReadCounts(**remaining),
            mode=mode,
            key=None,
            trial_key_tier=settings.trial_key_tier,
        )

    async def save_key(self, api_key: str, consent: bool) -> AiStatus:
        raise DemoRestrictedError()

    async def delete_key(self) -> AiStatus:
        raise DemoRestrictedError()
