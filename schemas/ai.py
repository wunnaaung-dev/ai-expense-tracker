from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, SecretStr


class AiReadCounts(BaseModel):
    text: int
    slip: int
    voice: int


class AiKeyInfo(BaseModel):
    """What the client may know about the saved key: never the key itself, only its last 4."""
    last4: str
    status: Literal["active", "invalid"]
    created_at: datetime
    last_used_at: Optional[datetime] = None


class AiStatus(BaseModel):
    limits: AiReadCounts
    remaining: AiReadCounts
    # none = no own key and every free read used up: only manual entry works.
    mode: Literal["trial", "own_key", "own_key_invalid", "none"]
    key: Optional[AiKeyInfo] = None
    # "free" = the app key is on Gemini's free tier; the frontend shows its data-use note.
    trial_key_tier: Literal["free", "paid"]


class AiKeyIn(BaseModel):
    # SecretStr so the key never shows in a repr or a log line. Shape and consent
    # are checked by AiKeyService, not here, so a 422 never echoes the key back.
    api_key: SecretStr
    consent: bool = False
