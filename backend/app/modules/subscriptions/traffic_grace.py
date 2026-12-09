"""LIMITED grace uses the paid counter as-is and a durable absolute reserve cap.

The panel user is not reset when a grace period is granted. The commercial
subscription remains authoritative, and a second reserve requires a verified
reset after the previous claim (including across plan replacement).
"""

import math
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from remnapy.enums import UserStatus
from remnapy.models import UserResponseDto

from app.core.constants import GB_TO_BYTES, INT64_MAX, MB_TO_BYTES
from app.core.enums import SubscriptionStatus
from app.core.utils.time import truncate_to_ms
from app.modules.plans import PlanDto
from app.modules.settings import GraceSettingsDto
from app.modules.subscriptions.dto import SubscriptionDto
from app.modules.subscriptions.grace import can_renew, grace_until_for
from app.modules.subscriptions.traffic_reset import next_traffic_reset


@dataclass(frozen=True)
class TrafficGraceClaim:
    until: datetime
    limit_bytes: int
    paid_limit_bytes: int
    budget_mb: int


def allowed(
    subscription: SubscriptionDto,
    plan: Optional[PlanDto],
    settings: GraceSettingsDto,
    now: datetime,
) -> bool:
    return (
        settings.enabled
        and settings.traffic_grace_enabled
        and settings.duration_days > 0
        and settings.traffic_limit_mb > 0
        and bool(settings.internal_squads)
        and not set(settings.internal_squads).intersection(subscription.internal_squads)
        and subscription.status is SubscriptionStatus.LIMITED
        and not subscription.paused_by_channel_leave
        and subscription.expire_at > now
        and subscription.effective_traffic_limit > 0
        and subscription.grace_until is None
        and subscription.panel_restore_due_at is None
        and can_renew(subscription, plan)
    )


def observed_usage(panel: UserResponseDto) -> Optional[int]:
    value = panel.used_traffic_bytes
    if not math.isfinite(value) or value < 0 or value >= INT64_MAX:
        return None
    return math.ceil(value)


def matches_paid(
    subscription: SubscriptionDto, panel: UserResponseDto, *, ignore_expiry: bool = False
) -> bool:
    return _matches(subscription, panel, reserve=False, ignore_expiry=ignore_expiry)


def _matches(
    row: SubscriptionDto, panel: UserResponseDto, *, reserve: bool, ignore_expiry: bool = False
) -> bool:
    expiry = row.grace_until if reserve else row.expire_at
    cap = row.limited_grace_limit_bytes if reserve else row.effective_traffic_limit * GB_TO_BYTES
    squads = (row.grace_traffic_squads or []) if reserve else row.internal_squads
    return (
        expiry is not None
        and panel.id == row.remnawave_user_id
        and (ignore_expiry or truncate_to_ms(panel.expire_at) == truncate_to_ms(expiry))
        and panel.traffic_limit_bytes == cap
        and panel.traffic_limit_strategy == row.traffic_limit_strategy
        and (panel.hwid_device_limit or 0) == row.effective_device_limit
        and {s.uuid for s in panel.active_internal_squads} == set(squads)
        and panel.external_squad_uuid
        == (row.grace_traffic_external_squad if reserve else row.external_squad)
        and panel.tag == (row.grace_traffic_tag if reserve else row.tag)
        and panel.subscription_url == row.url
    )


def build_claim(
    subscription: SubscriptionDto,
    settings: GraceSettingsDto,
    panel: UserResponseDto,
    now: datetime,
    previous_claim: Optional[datetime],
) -> Optional[TrafficGraceClaim]:
    # The caller checked the plan and the owner under the row lock.
    if panel.status is not UserStatus.LIMITED or not matches_paid(subscription, panel):
        return None
    used = observed_usage(panel)
    paid_cap = subscription.effective_traffic_limit * GB_TO_BYTES
    if used is None or used < paid_cap or paid_cap <= 0:
        return None
    marker = panel.last_traffic_reset_at
    if marker is not None and (marker.tzinfo is None or marker > now):
        return None
    if previous_claim is not None and (marker is None or marker <= previous_claim):
        return None
    budget = settings.traffic_limit_mb * MB_TO_BYTES
    if not 0 < budget <= INT64_MAX - used:
        return None
    # Do not extend paid time or move the panel's own periodic reset boundary.
    end = min(
        grace_until_for(settings, now),
        truncate_to_ms(subscription.expire_at) - timedelta(milliseconds=1),
    )
    boundary = next_traffic_reset(subscription.traffic_limit_strategy, panel.created_at, now)
    if boundary is not None:
        end = min(end, boundary)
    end = truncate_to_ms(end)
    if end <= now:
        return None
    return TrafficGraceClaim(
        until=end,
        limit_bytes=used + budget,
        paid_limit_bytes=paid_cap,
        budget_mb=settings.traffic_limit_mb,
    )


def matches_reserve(subscription: SubscriptionDto, panel: UserResponseDto) -> bool:
    return _matches(subscription, panel, reserve=True)


def commercial_status(subscription: SubscriptionDto, now: datetime) -> SubscriptionStatus:
    return (
        SubscriptionStatus.EXPIRED if subscription.expire_at <= now else SubscriptionStatus.LIMITED
    )


def quota_reset_observed(
    subscription: SubscriptionDto, panel: UserResponseDto, now: datetime
) -> bool:
    marker = panel.last_traffic_reset_at
    return (
        subscription.traffic_grace_claimed_at is not None
        and marker is not None
        and subscription.traffic_grace_claimed_at < marker <= now
    )


def paid_quota_restored(
    subscription: SubscriptionDto, panel: UserResponseDto, now: datetime
) -> bool:
    if subscription.expire_at <= now or subscription.traffic_grace_claimed_at is None:
        return False
    used = observed_usage(panel)
    cap = subscription.effective_traffic_limit * GB_TO_BYTES
    if used is None or cap <= 0 or used >= cap:
        return False
    return quota_reset_observed(subscription, panel, now) or cap > (
        subscription.grace_traffic_paid_limit_bytes or cap
    )
