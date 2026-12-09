from datetime import datetime
from typing import Optional
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.base import BaseSql


class TrafficCycleResolution(BaseSql):
    __tablename__ = "traffic_cycle_resolutions"
    __table_args__ = (
        CheckConstraint(
            "action IN ('accept', 'retry', 'retire')",
            name="traffic_cycle_resolution_action",
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    reset_id: Mapped[UUID] = mapped_column(
        ForeignKey("traffic_cycle_resets.id", ondelete="CASCADE"), index=True
    )
    action: Mapped[str]
    resolved_at: Mapped[datetime]
    previous_attempted_at: Mapped[datetime]
    previous_reset_at: Mapped[Optional[datetime]]
    previous_confirmed_at: Mapped[Optional[datetime]]
    previous_failure_code: Mapped[Optional[str]]
    observed_reset_at: Mapped[Optional[datetime]]
    reason: Mapped[str]
