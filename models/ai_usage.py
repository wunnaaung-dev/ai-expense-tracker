from sqlalchemy import Column, Date, ForeignKey, Integer, UniqueConstraint

from .base import Base


class AiUsage(Base):
    """Gemini calls one user made on one Bangkok day (the daily AI cap)."""
    __tablename__ = "ai_usage"
    __table_args__ = (
        UniqueConstraint("user_id", "day", name="uq_ai_usage_user_day"),
    )
    id = Column(Integer, primary_key=True)
    user_id = Column(Integer, ForeignKey("users.id", ondelete="CASCADE"), nullable=False)
    # The Bangkok calendar day (core/clock.today()), not UTC.
    day = Column(Date, nullable=False)
    calls = Column(Integer, nullable=False, default=0, server_default="0")
