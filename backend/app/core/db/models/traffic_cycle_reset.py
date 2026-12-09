from datetime import datetime
from typing import Optional
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, Index, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.base import BaseSql


class TrafficCycleReset(BaseSql):
    __tablename__ = "traffic_cycle_resets"
    __table_args__ = (
        UniqueConstraint("remnawave_user_id", "due_at", name="ux_traffic_cycle_reset_due"),
        CheckConstraint(
            "state IN ('attempted', 'confirmed', 'applied', 'review', 'retired')",
            name="traffic_cycle_reset_state",
        ),
        CheckConstraint(
            "state NOT IN ('confirmed', 'applied') OR confirmed_at IS NOT NULL",
            name="traffic_cycle_reset_confirmed",
        ),
        Index(
            "ux_traffic_cycle_reset_open",
            "remnawave_user_id",
            unique=True,
            postgresql_where=text("state IN ('attempted', 'confirmed', 'review')"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    subscription_id: Mapped[int] = mapped_column(
        ForeignKey("subscriptions.id", ondelete="CASCADE"), index=True
    )
    remnawave_user_id: Mapped[int]
    owner_id: Mapped[int]
    due_at: Mapped[datetime]
    attempted_at: Mapped[datetime]
    previous_reset_at: Mapped[Optional[datetime]]
    confirmed_at: Mapped[Optional[datetime]]
    state: Mapped[str]
    failure_code: Mapped[Optional[str]]
