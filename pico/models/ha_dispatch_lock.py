from datetime import datetime, timezone

from sqlalchemy import DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from pico.db.base import Base


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class HomeAssistantEntityDispatchLock(Base):
    """Durable cross-process per-entity dispatch lock and uncertain-outcome hold."""

    __tablename__ = "ha_entity_dispatch_locks"

    entity_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    owner_execution_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    owner_token: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="held", index=True)
    acquired_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utc_now)
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, index=True)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
