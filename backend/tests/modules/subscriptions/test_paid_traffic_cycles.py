import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Final, Optional
from uuid import UUID

import pytest
from remnapy.enums import TrafficLimitStrategy
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from app.core.constants import TIMEZONE
from app.core.db.models.subscription import Subscription
from app.core.db.models.traffic_cycle_reset import TrafficCycleReset
from app.core.db.models.user import User
from app.core.enums import Currency, PlanType, SubscriptionStatus
from app.core.exceptions import ValidationError
from app.modules.plans.dto import CreatePlanDto, UpdatePlanDto
from app.modules.plans.repository import PlanRepository
from app.modules.subscriptions.dto import CreateSubscriptionDto, PlanSnapshot, SubscriptionDto
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.traffic_cycle_repository import ResetState, TrafficCycleRepository
from app.modules.subscriptions.traffic_grid import core_period_for, next_point, on_grid, reset_proof
from app.modules.subscriptions.traffic_reset import next_traffic_reset
from app.modules.users.dto import CreateUserDto
from app.modules.users.repository import UserRepository
from tests.modules.subscriptions.factories import make_plan_snapshot

_ANCHOR: Final[datetime] = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)
_STEP: Final[timedelta] = timedelta(days=30)
_DUE: Final[datetime] = _ANCHOR + _STEP
_ROLLING: Final[TrafficLimitStrategy] = TrafficLimitStrategy.MONTH_ROLLING


def test_cycle_grid_stays_anchored_across_boundaries_and_delays() -> None:
    assert _DUE == datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)
    assert next_point(_ANCHOR, 30, _ANCHOR) == _DUE
    assert next_point(_ANCHOR, 30, _DUE - timedelta(microseconds=1)) == _DUE
    assert next_point(_ANCHOR, 30, _DUE) == _DUE + _STEP
    assert next_point(_ANCHOR, 30, _DUE + timedelta(seconds=55)) == _DUE + _STEP
    assert next_point(_ANCHOR, 30, _DUE + 4 * _STEP) == _DUE + 5 * _STEP
    assert on_grid(_ANCHOR, _DUE.astimezone(timezone(timedelta(hours=5))), 30)
    assert not on_grid(_ANCHOR, _ANCHOR, 30)
    assert not on_grid(_ANCHOR, _DUE + timedelta(microseconds=1), 30)


def test_grid_rejects_naive_timestamps_and_other_periods() -> None:
    with pytest.raises(ValueError):
        next_point(_ANCHOR.replace(tzinfo=None), 30, _ANCHOR)
    with pytest.raises(ValueError):
        next_point(_ANCHOR, 7, _ANCHOR)
    assert not on_grid(_ANCHOR, _ANCHOR.replace(tzinfo=None), 30)


@pytest.mark.parametrize("strategy", list(TrafficLimitStrategy))
def test_no_native_strategy_opts_in_implicitly(strategy: TrafficLimitStrategy) -> None:
    snapshot = make_plan_snapshot(traffic_limit_strategy=strategy)
    assert core_period_for(snapshot) is None
    assert "traffic_reset_by_core" not in snapshot.to_json()


def test_only_finite_paid_rolling_plans_can_opt_in() -> None:
    managed = make_plan_snapshot(traffic_limit_strategy=_ROLLING, traffic_reset_by_core=True)
    assert core_period_for(managed) == 30
    for invalid in (
        replace(managed, is_trial=True),
        replace(managed, traffic_limit=0),
        replace(managed, traffic_limit_strategy=TrafficLimitStrategy.MONTH),
    ):
        with pytest.raises(ValidationError):
            core_period_for(invalid)


def test_proof_rejects_old_or_future_marker() -> None:
    now = _DUE + timedelta(seconds=30)
    kwargs = {"previous": _ANCHOR, "attempted_at": _DUE, "due_at": _DUE, "now": now}
    assert reset_proof(None, **kwargs) is None
    assert reset_proof(_ANCHOR, **kwargs) is None
    assert reset_proof(_DUE - timedelta(seconds=3), **kwargs) is None
    assert reset_proof(now + timedelta(seconds=3), **kwargs) is None
    assert reset_proof(_DUE.replace(tzinfo=None), **kwargs) is None
    assert reset_proof(_DUE + timedelta(seconds=1), **kwargs) == _DUE + timedelta(seconds=1)


async def test_flag_is_opt_in_and_trial_snapshot_stays_native(
    plan_repository: PlanRepository,
) -> None:
    plan = await plan_repository.create(
        CreatePlanDto(
            name="Monthly",
            public_code="monthly",
            type=PlanType.BOTH,
            traffic_limit_strategy=_ROLLING,
            traffic_limit=100,
            device_limit=3,
        )
    )
    assert not plan.traffic_reset_by_core
    managed = await plan_repository.update(
        UpdatePlanDto(plan_id=plan.id, traffic_reset_by_core=True)
    )
    assert core_period_for(managed) == 30
    for trial in (False, True):
        snapshot = PlanSnapshot.from_plan(
            managed,
            price_paid=Decimal("100"),
            currency=Currency.RUB,
            duration_days=90,
            is_trial=trial,
        )
        assert snapshot.traffic_reset_by_core is (not trial)

    with pytest.raises(IntegrityError, match="ck_plans_core_reset_strategy"):
        await plan_repository.update(UpdatePlanDto(plan_id=plan.id, traffic_limit=0))


async def _create(
    session: AsyncSession,
    *,
    managed: bool = True,
    expiry: datetime = _DUE + 3 * _STEP,
) -> SubscriptionDto:
    owner = await UserRepository(session).create(CreateUserDto(name="monthly", telegram_id=731050))
    return await SubscriptionRepository(session).create(
        CreateSubscriptionDto(
            user_id=owner.id,
            remnawave_user_id=731051,
            status=SubscriptionStatus.LIMITED,
            traffic_limit=100,
            device_limit=3,
            traffic_limit_strategy=_ROLLING,
            expire_at=expiry,
            url="https://example.test/monthly",
            plan_snapshot=make_plan_snapshot(
                traffic_limit_strategy=_ROLLING,
                traffic_reset_by_core=managed,
            ),
            traffic_cycle_anchor_at=_ANCHOR if managed else None,
            traffic_cycle_period_days=30 if managed else None,
            traffic_cycle_next_at=_DUE if managed else None,
        )
    )


async def _claim(
    journal: TrafficCycleRepository,
    sub: SubscriptionDto,
    now: datetime = _DUE,
    due: datetime = _DUE,
) -> Optional[UUID]:
    return await journal.claim(subscription_id=sub.id, due=due, now=now, previous_reset=_ANCHOR)


async def test_native_subscription_cannot_acquire_a_core_cycle(session: AsyncSession) -> None:
    sub = await _create(session, managed=False)
    assert sub.traffic_limit_strategy is _ROLLING
    assert next_traffic_reset(sub.traffic_limit_strategy, _ANCHOR, _ANCHOR) == datetime(
        2026, 2, 28, tzinfo=TIMEZONE
    )
    assert not sub.managed_traffic_cycle
    assert sub.traffic_reset_at is None
    assert await _claim(TrafficCycleRepository(session), sub) is None
    assert await session.scalar(select(TrafficCycleReset.id)) is None
    with pytest.raises(IntegrityError, match="ck_subscriptions_traffic_cycle_grid"):
        await session.execute(
            update(Subscription)
            .where(Subscription.id == sub.id)
            .values(
                traffic_cycle_anchor_at=_ANCHOR,
                traffic_cycle_next_at=_DUE,
                traffic_cycle_period_days=30,
            )
        )


async def test_no_reset_at_term_end(session: AsyncSession) -> None:
    sub = await _create(session, expiry=_DUE)
    assert sub.traffic_reset_at is None
    assert await _claim(TrafficCycleRepository(session), sub) is None


async def test_off_grid_timestamp_rejected(session: AsyncSession) -> None:
    sub = await _create(session)
    with pytest.raises(IntegrityError, match="ck_subscriptions_traffic_cycle_grid"):
        await session.execute(
            update(Subscription)
            .where(Subscription.id == sub.id)
            .values(
                traffic_cycle_next_at=_DUE + timedelta(microseconds=1),
            )
        )


async def test_retry_cannot_reopen_review_or_start_another_period(session: AsyncSession) -> None:
    sub = await _create(session)
    journal = TrafficCycleRepository(session)
    attempt = await _claim(journal, sub)
    assert attempt is not None
    assert await journal.review(attempt, "unverified")
    assert not await journal.confirm(attempt, _DUE, _DUE)
    assert not await journal.complete(attempt, _DUE)
    assert await _claim(journal, sub) is None
    later = _DUE + _STEP
    await session.execute(
        update(Subscription).where(Subscription.id == sub.id).values(traffic_cycle_next_at=later)
    )
    assert await _claim(journal, sub, later, later) is None
    assert (await session.scalars(select(TrafficCycleReset.state))).all() == [ResetState.REVIEW]


async def test_journal_replay_cannot_apply_twice_or_shift_the_grid(session: AsyncSession) -> None:
    sub = await _create(session)
    assert sub.managed_traffic_cycle
    assert sub.traffic_reset_at == _DUE
    journal = TrafficCycleRepository(session)
    assert await _claim(journal, sub, _DUE - timedelta(seconds=1)) is None
    attempt = await _claim(journal, sub)
    assert attempt is not None
    assert await _claim(journal, sub) is None
    assert not await journal.complete(attempt, _DUE)
    assert not await journal.confirm(attempt, _ANCHOR, _DUE)
    marker = _DUE + timedelta(seconds=10)
    assert await journal.confirm(attempt, marker, marker)
    assert not await journal.complete(attempt, _DUE)
    assert not await journal.confirm(attempt, _DUE, _DUE)
    assert await journal.complete(attempt, _DUE + timedelta(minutes=5))
    assert not await journal.complete(attempt, _DUE)
    assert not await journal.review(attempt, "late")
    restored = await SubscriptionRepository(session).get_by_id(sub.id)
    assert restored.traffic_cycle_anchor_at == _ANCHOR
    assert restored.traffic_cycle_next_at == _DUE + _STEP
    assert restored.traffic_cycle_last_reset_at == marker
    assert restored.expire_at == sub.expire_at
    assert (await session.scalars(select(TrafficCycleReset.state))).all() == [ResetState.APPLIED]

    # Replaying an older profile snapshot must not reopen an applied boundary.
    await session.execute(
        update(Subscription).where(Subscription.id == sub.id).values(traffic_cycle_next_at=_DUE)
    )
    assert await _claim(journal, sub) is None
    later = _DUE + _STEP
    await session.execute(
        update(Subscription).where(Subscription.id == sub.id).values(traffic_cycle_next_at=later)
    )
    assert await _claim(journal, sub, later, later) is not None


async def test_two_committed_claims_have_one_winner(engine: AsyncEngine) -> None:
    async def claim(sub: SubscriptionDto) -> Optional[UUID]:
        async with AsyncSession(engine) as session:
            token = await _claim(TrafficCycleRepository(session), sub)
            await session.commit()
            return token

    async with AsyncSession(engine, expire_on_commit=False) as setup:
        sub = await _create(setup)
        await setup.commit()
    try:
        results = await asyncio.gather(claim(sub), claim(sub))
        assert results.count(None) == 1
        async with AsyncSession(engine) as check:
            tokens = (await check.scalars(select(TrafficCycleReset.id))).all()
            assert len(tokens) == 1
            assert tokens[0] in results
    finally:
        async with engine.begin() as conn:
            await conn.execute(delete(User).where(User.id == sub.user_id))
