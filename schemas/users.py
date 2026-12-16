from datetime import datetime
from typing import Optional

from pydantic import BaseModel

from models.users import User


class UserOut(BaseModel):
    """GET /api/auth/me. Provider identities (google_sub, notion_user_id) stay server-side:
    the client only learns which providers are linked."""
    id: int
    email: Optional[str]
    name: Optional[str]
    avatar_url: Optional[str]
    default_storage_provider: str
    default_currency: str
    default_payment_channel: str
    week_start: str
    created_at: datetime
    google_connected: bool
    notion_connected: bool
    is_demo: bool = False
    demo_expires_at: Optional[datetime] = None

    @classmethod
    def from_user(cls, user: User) -> "UserOut":
        is_demo = bool(getattr(user, "is_demo", False))
        return cls(
            id=user.id,
            email=user.email,
            name=user.name,
            avatar_url=user.avatar_url,
            default_storage_provider=user.default_storage_provider,
            default_currency=user.default_currency,
            default_payment_channel=user.default_payment_channel,
            week_start=user.week_start,
            created_at=user.created_at,
            google_connected=user.google_sub is not None,
            notion_connected=user.notion_user_id is not None,
            is_demo=is_demo,
            demo_expires_at=getattr(user, "expires_at", None) if is_demo else None,
        )
