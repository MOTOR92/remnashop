from datetime import datetime, timedelta, timezone
from typing import Final, Optional, Union

from remnapy.enums import TrafficLimitStrategy

from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.plans import PlanDto
from app.modules.subscriptions.dto import PlanSnapshot

_PERIOD_DAYS: Final[int] = 30
RESET_CLOCK_SKEW: Final[timedelta] = timedelta(seconds=2)


def core_period_for(plan: Union[PlanSnapshot, PlanDto]) -> Optional[int]:
    if not plan.traffic_reset_by_core:
        return None
    if plan.traffic_limit_strategy is not TrafficLimitStrategy.MONTH_ROLLING:
        raise ValidationError("Invalid Core reset strategy", code=ErrorCode.PLAN_NOT_AVAILABLE)
    if plan.is_trial or plan.traffic_limit <= 0:
        raise ValidationError(
            "Core reset needs finite non-trial traffic", code=ErrorCode.PLAN_NOT_AVAILABLE
        )
    return _PERIOD_DAYS


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("A quota timestamp must be timezone-aware")
    return value.astimezone(timezone.utc)


def next_point(anchor: datetime, days: int, now: datetime) -> datetime:
    if days != _PERIOD_DAYS:
        raise ValueError("Invalid paid quota cadence")
    anchor, now = _utc(anchor), _utc(now)
    step = timedelta(days=days)
    periods = max(1, (now - anchor) // step + 1)
    return anchor + periods * step


def on_grid(anchor: datetime, due: datetime, days: int) -> bool:
    if days != _PERIOD_DAYS or any(value.utcoffset() is None for value in (anchor, due)):
        return False
    anchor, due = _utc(anchor), _utc(due)
    return due > anchor and (due - anchor) % timedelta(days=days) == timedelta(0)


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
        marker >= attempted_at - RESET_CLOCK_SKEW
        and marker >= due_at - RESET_CLOCK_SKEW
        and marker <= now + RESET_CLOCK_SKEW
    ):
        return None
    return marker
