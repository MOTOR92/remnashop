from datetime import datetime
from typing import Optional

from sqlalchemy import BigInteger, CheckConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.core.db.base import BaseSql


class RenewalPinResolution(BaseSql):
    __tablename__ = "renewal_pin_resolutions"
    __table_args__ = (
        CheckConstraint(
            "order_status IN ('REFUNDED', 'CANCELED', 'FAILED')",
            name="terminal_order",
        ),
        CheckConstraint(
            "action IN ('verify', 'restore_expiry', 'disable_expired')",
            name="action",
        ),
    )

    order_id: Mapped[int] = mapped_column(primary_key=True)
    claimed_at: Mapped[datetime] = mapped_column(primary_key=True)
    subscription_id: Mapped[int]
    owner_id: Mapped[int]
    panel_id: Mapped[int]
    order_status: Mapped[str]
    pinned_expire_at: Mapped[datetime]
    pinned_added_days: Mapped[Optional[int]]
    paid_expire_at: Mapped[datetime]
    panel_expire_before: Mapped[datetime]
    panel_expire_after: Mapped[datetime]
    panel_status_after: Mapped[str]
    observed_reset_at: Mapped[Optional[datetime]]
    used_before: Mapped[int] = mapped_column(BigInteger)
    used_after: Mapped[int] = mapped_column(BigInteger)
    action: Mapped[str]
    reason: Mapped[str]
    resolved_at: Mapped[datetime]
