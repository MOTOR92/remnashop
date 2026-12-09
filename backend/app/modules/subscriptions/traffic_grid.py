from datetime import datetime, timedelta, timezone
from typing import Final, Optional, Union

from remnapy.enums import TrafficLimitStrategy

from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.plans import PlanDto
from app.modules.subscriptions.dto import PlanSnapshot, SubscriptionDto

_PERIOD_DAYS: Final[dict[TrafficLimitStrategy, int]] = {
    TrafficLimitStrategy.DAY: 1,
    TrafficLimitStrategy.WEEK: 7,
    TrafficLimitStrategy.MONTH: 30,
    TrafficLimitStrategy.MONTH_ROLLING: 30,
}
_CLOCK_SKEW: Final[timedelta] = timedelta(seconds=2)


def period_for(plan: Union[PlanSnapshot, PlanDto]) -> Optional[int]:
    if plan.is_trial or plan.traffic_limit <= 0:
        return None
    return _PERIOD_DAYS.get(plan.traffic_limit_strategy)


def core_period_for(plan: Union[PlanSnapshot, PlanDto]) -> Optional[int]:
    """The new strategy is opt-in per plan; native strategies keep panel ownership."""
    if not plan.traffic_reset_by_core:
        return None
    if plan.traffic_limit_strategy is not TrafficLimitStrategy.MONTH_ROLLING:
        raise ValidationError("Invalid Core reset strategy", code=ErrorCode.PLAN_NOT_AVAILABLE)
    period = period_for(plan)
    if period is None:
        raise ValidationError(
            "Core reset needs finite non-trial traffic", code=ErrorCode.PLAN_NOT_AVAILABLE
        )
    return period


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("A quota timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def next_point(anchor: datetime, days: int, now: datetime) -> datetime:
    if days not in _PERIOD_DAYS.values():
        raise ValueError("Invalid paid quota cadence")
    anchor, now = _utc(anchor), _utc(now)
    step = timedelta(days=days)
    periods = max(1, (now - anchor) // step + 1)
    return anchor + periods * step


def on_grid(anchor: datetime, due: datetime, days: int) -> bool:
    if days not in _PERIOD_DAYS.values() or any(
        value.utcoffset() is None for value in (anchor, due)
    ):
        return False
    anchor, due = _utc(anchor), _utc(due)
    return due > anchor and (due - anchor) % timedelta(days=days) == timedelta(0)


def compatible(subscription: SubscriptionDto, plan: Union[PlanSnapshot, PlanDto]) -> bool:
    if not subscription.managed_traffic_cycle:
        return not plan.traffic_reset_by_core
    return period_for(plan) == subscription.traffic_cycle_period_days


def assert_cycle_purchase_compatible(
    subscription: SubscriptionDto,
    plan: Union[PlanSnapshot, PlanDto],
    *,
    renewal: bool,
    now: datetime,
) -> None:
    # Ownership of a live profile cannot be transferred by a regular purchase.
    # An explicit migration is needed, not a second counter reset. Legacy
    # enrolled cycles without the new plan flag can still renew on their grid.
    ownership_changed = (
        subscription.managed_traffic_cycle
        and not plan.traffic_reset_by_core
        and (subscription.plan_snapshot.traffic_reset_by_core or not renewal)
    )
    if ownership_changed or not compatible(subscription, plan):
        raise ValidationError(
            "Cannot change reset ownership or the cadence of a managed quota cycle",
            code=ErrorCode.RENEW_PLAN_MISMATCH if renewal else ErrorCode.PLAN_NOT_AVAILABLE,
        )
    if not subscription.managed_traffic_cycle:
        return
    if (
        renewal
        and subscription.expire_at > now
        and plan.traffic_limit != subscription.traffic_limit
    ):
        raise ValidationError(
            "A renewal cannot change the current period's quota",
            code=ErrorCode.RENEW_PLAN_MISMATCH,
        )


def reset_proof(
    marker: Optional[datetime],
    *,
    previous: Optional[datetime],
    attempted_at: datetime,
    due_at: datetime,
    now: datetime,
) -> Optional[datetime]:
    if marker is None or any(
        value.utcoffset() is None for value in (marker, attempted_at, due_at, now)
    ):
        return None
    if previous is not None and (previous.utcoffset() is None or marker <= previous):
        return None
    if not (
        marker >= attempted_at - _CLOCK_SKEW
        and marker >= due_at - _CLOCK_SKEW
        and marker <= now + _CLOCK_SKEW
    ):
        return None
    return marker
