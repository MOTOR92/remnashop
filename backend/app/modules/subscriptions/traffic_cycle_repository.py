from datetime import datetime
from enum import StrEnum, auto
from typing import Optional
from uuid import UUID, uuid4

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.subscription import Subscription
from app.core.db.models.traffic_cycle_reset import TrafficCycleReset
from app.core.enums import SubscriptionStatus
from app.modules.subscriptions.dto import LIVE_STATUSES
from app.modules.subscriptions.traffic_grid import RESET_CLOCK_SKEW, next_point, reset_proof


class ResetState(StrEnum):
    ATTEMPTED = auto()
    CONFIRMED = auto()
    APPLIED = auto()
    REVIEW = auto()


class TrafficCycleRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def claim(
        self,
        *,
        subscription_id: int,
        due: datetime,
        now: datetime,
        previous_reset: Optional[datetime],
    ) -> Optional[UUID]:
        """Only the caller that inserted a new journal entry gets its id."""
        row = await self.session.scalar(
            select(Subscription)
            .where(
                Subscription.id == subscription_id,
                Subscription.status.in_(LIVE_STATUSES),
                Subscription.traffic_cycle_next_at == due,
                Subscription.traffic_cycle_next_at <= now,
                Subscription.expire_at > now,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is None:
            return None
        result = await self.session.execute(
            pg_insert(TrafficCycleReset)
            .values(
                id=uuid4(),
                subscription_id=row.id,
                remnawave_user_id=row.remnawave_user_id,
                owner_id=row.user_id,
                due_at=due,
                attempted_at=now,
                previous_reset_at=previous_reset,
                state=ResetState.ATTEMPTED,
            )
            .on_conflict_do_nothing()
            .returning(TrafficCycleReset.id)
        )
        return result.scalar_one_or_none()

    async def confirm(self, attempt_id: UUID, marker: datetime, now: datetime) -> bool:
        attempt = await self.session.scalar(
            select(TrafficCycleReset)
            .where(
                TrafficCycleReset.id == attempt_id,
                TrafficCycleReset.state == ResetState.ATTEMPTED,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if attempt is None:
            return False
        proof = reset_proof(
            marker,
            previous=attempt.previous_reset_at,
            attempted_at=attempt.attempted_at,
            due_at=attempt.due_at,
            now=now,
        )
        if proof is None:
            return False
        attempt.confirmed_at = proof
        attempt.state = ResetState.CONFIRMED
        await self.session.flush()
        return True

    async def review(self, attempt_id: UUID, reason: str) -> bool:
        result = await self.session.execute(
            update(TrafficCycleReset)
            .where(
                TrafficCycleReset.id == attempt_id,
                TrafficCycleReset.state.in_((ResetState.ATTEMPTED, ResetState.CONFIRMED)),
            )
            .values(state=ResetState.REVIEW, failure_code=reason[:64])
            .returning(TrafficCycleReset.id)
        )
        return result.scalar_one_or_none() is not None

    async def complete(self, attempt_id: UUID, now: datetime) -> bool:
        result = await self.session.execute(
            select(TrafficCycleReset, Subscription)
            .join(Subscription, Subscription.id == TrafficCycleReset.subscription_id)
            .where(
                TrafficCycleReset.id == attempt_id,
                TrafficCycleReset.state == ResetState.CONFIRMED,
                TrafficCycleReset.attempted_at <= now,
                TrafficCycleReset.confirmed_at <= now + RESET_CLOCK_SKEW,
                Subscription.status != SubscriptionStatus.DELETED,
                Subscription.user_id == TrafficCycleReset.owner_id,
                Subscription.remnawave_user_id == TrafficCycleReset.remnawave_user_id,
                Subscription.traffic_cycle_next_at == TrafficCycleReset.due_at,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        pair = result.one_or_none()
        if pair is None:
            return False
        attempt, row = pair
        assert row.traffic_cycle_anchor_at is not None and row.traffic_cycle_period_days is not None
        row.traffic_cycle_next_at = next_point(
            row.traffic_cycle_anchor_at, row.traffic_cycle_period_days, now
        )
        row.traffic_cycle_last_reset_at = attempt.confirmed_at
        attempt.state = ResetState.APPLIED
        await self.session.flush()
        return True
