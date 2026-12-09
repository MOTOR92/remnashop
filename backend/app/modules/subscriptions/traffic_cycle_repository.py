from datetime import datetime
from typing import Final, Optional
from uuid import UUID, uuid4

from sqlalchemy import exists, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.subscription import Subscription
from app.core.db.models.traffic_cycle_reset import TrafficCycleReset
from app.core.enums import SubscriptionStatus
from app.modules.subscriptions.traffic_grid import next_point

OPEN_STATES: Final[tuple[str, ...]] = ("attempted", "confirmed", "review")


class TrafficCycleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def open_reset(self, panel_id: int) -> Optional[TrafficCycleReset]:
        attempt: Optional[TrafficCycleReset] = await self.session.scalar(
            select(TrafficCycleReset)
            .where(
                TrafficCycleReset.remnawave_user_id == panel_id,
                TrafficCycleReset.state.in_(OPEN_STATES),
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )

        return attempt

    async def due_ids(self, now: datetime, limit: int) -> list[int]:
        review = exists(
            select(TrafficCycleReset.id).where(
                TrafficCycleReset.remnawave_user_id == Subscription.remnawave_user_id,
                TrafficCycleReset.state == "review",
            )
        )
        pending = exists(
            select(TrafficCycleReset.id).where(
                TrafficCycleReset.remnawave_user_id == Subscription.remnawave_user_id,
                TrafficCycleReset.state.in_(("attempted", "confirmed")),
            )
        )
        ids = await self.session.scalars(
            select(Subscription.id)
            .where(
                Subscription.traffic_cycle_next_at <= now,
                Subscription.status != SubscriptionStatus.DELETED,
                ~review,
                (
                    pending
                    | (
                        (Subscription.expire_at > now)
                        & Subscription.status.in_(
                            (SubscriptionStatus.ACTIVE, SubscriptionStatus.LIMITED)
                        )
                        & Subscription.is_trial.is_(False)
                        & (Subscription.traffic_limit > 0)
                    )
                ),
            )
            .order_by(
                Subscription.traffic_cycle_scan_at.asc().nulls_first(),
                Subscription.traffic_cycle_next_at.asc(),
                Subscription.id.asc(),
            )
            .limit(limit)
        )
        return list(ids)

    async def mark_scan(self, subscription_id: int, now: datetime) -> None:
        await self.session.execute(
            update(Subscription)
            .where(Subscription.id == subscription_id)
            .values(traffic_cycle_scan_at=now)
        )

    async def claim(
        self,
        *,
        subscription_id: int,
        panel_id: int,
        owner_id: int,
        due: datetime,
        now: datetime,
        previous_reset: Optional[datetime],
    ) -> UUID:
        if due > now:
            raise ValueError("A quota reset cannot be claimed before it is due")
        claim = TrafficCycleReset(
            id=uuid4(),
            subscription_id=subscription_id,
            remnawave_user_id=panel_id,
            owner_id=owner_id,
            due_at=due,
            attempted_at=now,
            previous_reset_at=previous_reset,
            state="attempted",
        )
        self.session.add(claim)
        await self.session.flush()
        return claim.id

    async def confirm(self, attempt: TrafficCycleReset, marker: datetime) -> None:
        if attempt.state != "attempted":
            raise ValueError("Only an attempted reset can be confirmed")
        attempt.confirmed_at = marker
        attempt.state = "confirmed"
        await self.session.flush()

    async def review(self, attempt: TrafficCycleReset, reason: str) -> None:
        if attempt.state not in ("attempted", "confirmed"):
            raise ValueError("Only an unresolved reset can require review")
        attempt.state = "review"
        attempt.failure_code = reason[:64]
        await self.session.flush()

    async def complete(self, attempt: TrafficCycleReset, now: datetime) -> None:
        row = await self.session.scalar(
            select(Subscription)
            .where(Subscription.id == attempt.subscription_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if (
            row is None
            or row.status is SubscriptionStatus.DELETED
            or row.user_id != attempt.owner_id
            or row.remnawave_user_id != attempt.remnawave_user_id
            or row.traffic_cycle_next_at != attempt.due_at
            or row.traffic_cycle_anchor_at is None
            or row.traffic_cycle_period_days is None
            or attempt.state != "confirmed"
            or attempt.confirmed_at is None
        ):
            raise RuntimeError("Cycle changed before reset completion")
        row.traffic_cycle_last_reset_at = attempt.confirmed_at
        row.traffic_cycle_next_at = next_point(
            row.traffic_cycle_anchor_at, row.traffic_cycle_period_days, now
        )
        row.traffic_cycle_scan_at = now
        attempt.state = "applied"
        await self.session.flush()
