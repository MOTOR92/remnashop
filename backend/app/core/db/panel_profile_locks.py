from typing import Final

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.subscription import Subscription
from app.core.db.models.subscription_purchase_idempotency import SubscriptionPurchaseIdempotency
from app.core.db.models.traffic_cycle_reset import TrafficCycleReset
from app.core.enums import SubscriptionStatus
from app.core.error_codes import ErrorCode
from app.core.exceptions import ConflictError, RetryableTaskError

PANEL_PROFILE_LOCK_NAMESPACE: Final[int] = 8221944
PROFILE_LOCK_ENGINE_KEY: Final[str] = "panel_profile_lock_engine"


class PanelProfileBusyError(ConflictError, RetryableTaskError):
    def __init__(self, message: str = "Subscription profile is being changed") -> None:
        super().__init__(message, code=ErrorCode.REQUEST_INVALID)


async def try_profile_transaction_lock(session: AsyncSession, panel_id: int) -> None:
    acquired = await session.scalar(
        text("SELECT pg_try_advisory_xact_lock(:ns,:id)"),
        {"ns": PANEL_PROFILE_LOCK_NAMESPACE, "id": panel_id},
    )
    if not acquired:
        raise PanelProfileBusyError()


async def lock_owned_profiles(
    session: AsyncSession, user_ids: list[int], *, reject_open_reset: bool = False
) -> None:
    # Called by account operations already inside a transaction. Never wait
    # here while holding a user lock: the quota worker may need that user.
    ids = list(
        await session.scalars(
            select(Subscription.remnawave_user_id)
            .where(
                Subscription.user_id.in_(user_ids),
                Subscription.status != SubscriptionStatus.DELETED,
                (Subscription.traffic_cycle_anchor_at.is_not(None) | Subscription.is_trial),
            )
            .order_by(Subscription.remnawave_user_id)
        )
    )
    for panel_id in ids:
        await try_profile_transaction_lock(session, panel_id)
    if (
        reject_open_reset
        and ids
        and await session.scalar(
            select(TrafficCycleReset.id)
            .where(
                TrafficCycleReset.remnawave_user_id.in_(ids),
                TrafficCycleReset.state.in_(("attempted", "confirmed", "review")),
            )
            .limit(1)
        )
        is not None
    ):
        raise ConflictError(
            "Reconcile the quota reset before transferring account ownership",
            code=ErrorCode.MERGE_PREVIEW_STALE,
        )

    if reject_open_reset and ids:
        pin = SubscriptionPurchaseIdempotency
        pending = await session.scalar(
            select(pin.key)
            .join(Subscription, Subscription.id == pin.renew_subscription_id)
            .where(
                Subscription.remnawave_user_id.in_(ids),
                pin.subscription_id.is_(None),
                pin.renew_expire_at.is_not(None),
            )
            .limit(1)
        )
        if pending is not None:
            raise ConflictError(
                "Reconcile the unfinished renewal before transferring account ownership",
                code=ErrorCode.MERGE_PREVIEW_STALE,
            )
