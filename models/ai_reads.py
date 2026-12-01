from datetime import datetime, timezone

from sqlalchemy import CheckConstraint, Column, Date, DateTime, ForeignKey, Integer, String, Text

from .base import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class AiTrialUsage(Base):
    """A user's lifetime free reads of one kind on the app's Gemini key.

    `reserved` counts reads taken by requests still waiting on Gemini: a usable
    answer moves one to `used`, anything else hands it back.
    """
    __tablename__ = "ai_trial_usage"
    __table_args__ = (
        CheckConstraint("kind IN ('text', 'slip', 'voice')", name="ck_ai_trial_usage_kind"),
        CheckConstraint("used >= 0 AND reserved >= 0", name="ck_ai_trial_usage_counts"),
    )
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    kind = Column(String(8), primary_key=True)
    used = Column(Integer, nullable=False, default=0, server_default="0")
    reserved = Column(Integer, nullable=False, default=0, server_default="0")
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)


class UserApiKey(Base):
    """The user's own Gemini key (Fernet-encrypted). While it exists, every read uses it."""
    __tablename__ = "user_api_keys"
    __table_args__ = (
        CheckConstraint("status IN ('active', 'invalid')", name="ck_user_api_keys_status"),
    )
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    provider = Column(String, nullable=False, default="gemini", server_default="gemini")
    ciphertext = Column(Text, nullable=False)
    last4 = Column(String(4), nullable=False)
    # Which AI_KEY_ENCRYPTION_KEYS generation encrypted it (core/crypto.encrypt_ai_key).
    key_version = Column(Integer, nullable=False, default=1, server_default="1")
    status = Column(String, nullable=False, default="active", server_default="active")
    created_at = Column(DateTime(timezone=True), nullable=False, default=_now)
    updated_at = Column(DateTime(timezone=True), nullable=False, default=_now, onupdate=_now)
    last_used_at = Column(DateTime(timezone=True), nullable=True)
    last_error_at = Column(DateTime(timezone=True), nullable=True)
    # When the user agreed to have the key stored (the consent checkbox), for audit.
    consent_at = Column(DateTime(timezone=True), nullable=False, default=_now)


class AiTrialDaily(Base):
    """Trial Gemini calls across all users on one Bangkok day (TRIAL_GLOBAL_DAILY_CAP)."""
    __tablename__ = "ai_trial_daily"
    day = Column(Date, primary_key=True)
    calls = Column(Integer, nullable=False, default=0, server_default="0")
