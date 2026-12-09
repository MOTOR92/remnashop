from datetime import datetime, timedelta, timezone
from typing import Final
import pytest
from remnapy.enums import TrafficLimitStrategy
from app.modules.subscriptions.traffic_grid import next_point, on_grid, period_for, reset_proof
from tests.modules.subscriptions.factories import make_plan_snapshot


_ANCHOR: Final[datetime] = datetime(2026, 1, 31, 12, 0, tzinfo=timezone.utc)


@pytest.mark.parametrize("days", [1, 7, 30])
def test_cycle_grid_stays_anchored_after_delayed_execution(days: int) -> None:
    step = timedelta(days=days)
    due = _ANCHOR + step
    assert next_point(_ANCHOR, days, _ANCHOR) == due
    assert next_point(_ANCHOR, days, due + timedelta(seconds=55)) == due + step
    assert next_point(_ANCHOR, days, due + 4 * step) == due + 5 * step
    assert on_grid(_ANCHOR, due, days)
    assert not on_grid(_ANCHOR, due + timedelta(seconds=1), days)


def test_periods_use_fixed_utc_days() -> None:
    plan = make_plan_snapshot(traffic_limit_strategy=TrafficLimitStrategy.MONTH_ROLLING)
    assert period_for(plan) == 30
    assert next_point(_ANCHOR, 30, _ANCHOR) == datetime(2026, 3, 2, 12, 0, tzinfo=timezone.utc)
    assert period_for(make_plan_snapshot(is_trial=True)) is None
    assert period_for(make_plan_snapshot(traffic_limit=0)) is None
    assert (
        period_for(make_plan_snapshot(traffic_limit_strategy=TrafficLimitStrategy.NO_RESET)) is None
    )


def test_grid_rejects_naive_timestamps() -> None:
    with pytest.raises(ValueError):
        next_point(_ANCHOR.replace(tzinfo=None), 30, _ANCHOR)
    assert not on_grid(_ANCHOR, _ANCHOR.replace(tzinfo=None), 30)


def test_proof_rejects_old_or_future_marker() -> None:
    due = _ANCHOR + timedelta(days=30)
    now = due + timedelta(seconds=30)
    kwargs = {"previous": due - timedelta(days=30), "attempted_at": due, "due_at": due, "now": now}
    assert reset_proof(None, **kwargs) is None
    assert reset_proof(kwargs["previous"], **kwargs) is None
    assert reset_proof(due - timedelta(seconds=3), **kwargs) is None
    assert reset_proof(now + timedelta(seconds=3), **kwargs) is None
    assert reset_proof(due.replace(tzinfo=None), **kwargs) is None
    assert reset_proof(due + timedelta(seconds=1), **kwargs) == due + timedelta(seconds=1)
