from datetime import datetime
from typing import Final, Optional

from sqlalchemy import delete, exists, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.credit_segment import CreditSegment
from app.core.db.models.renewal_pin_resolution import RenewalPinResolution
from app.core.db.models.subscription import Subscription
from app.core.db.models.subscription_purchase_idempotency import SubscriptionPurchaseIdempotency
from app.core.db.models.transaction import Transaction
from app.core.enums import PurchaseType, SubscriptionStatus, TransactionStatus
from app.modules.subscriptions.renewal_recovery_dto import (
    PendingRenewal,
    RenewalPanelEvidence,
    RenewalResolutionAction,
)

TERMINAL_RENEWAL_STATUSES: Final[frozenset[TransactionStatus]] = frozenset(
    {TransactionStatus.REFUNDED, TransactionStatus.CANCELED, TransactionStatus.FAILED}
)


class RenewalRecoveryRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def list_order_ids(self, limit: int) -> list[int]:
        pin = SubscriptionPurchaseIdempotency
        ids = await self.session.scalars(
            select(Transaction.id)
            .join(pin, pin.key == Transaction.idempotency_key)
            .join(Subscription, Subscription.id == pin.renew_subscription_id)
            .where(
                pin.subscription_id.is_(None),
                pin.renew_expire_at.is_not(None),
                Subscription.traffic_cycle_anchor_at.is_not(None),
                Transaction.status.in_(TERMINAL_RENEWAL_STATUSES),
            )
            .order_by(pin.created_at, Transaction.id)
            .limit(limit)
        )
        return list(ids)

    async def pending(self, order_id: int, *, lock: bool = False) -> Optional[PendingRenewal]:
        query = select(Transaction).where(Transaction.id == order_id)
        if lock:
            # Match the order->claim lock order of native claim().
            query = query.with_for_update()
        order = await self.session.scalar(query.execution_options(populate_existing=True))
        if order is None:
            return None
        pin_query = select(SubscriptionPurchaseIdempotency).where(
            SubscriptionPurchaseIdempotency.key == order.idempotency_key
        )
        if lock:
            pin_query = pin_query.with_for_update()
        pin = await self.session.scalar(pin_query.execution_options(populate_existing=True))
        if (
            pin is None
            or pin.subscription_id is not None
            or pin.renew_expire_at is None
            or pin.renew_subscription_id is None
        ):
            return None
        subscription = await self.session.get(
            Subscription, pin.renew_subscription_id, populate_existing=True
        )
        if subscription is None or subscription.traffic_cycle_anchor_at is None:
            return None
        target = (
            await self.session.get(
                Subscription, order.target_subscription_id, populate_existing=True
            )
            if order.target_subscription_id is not None
            else None
        )
        has_segment = bool(
            await self.session.scalar(
                select(exists().where(CreditSegment.payment_key == order.idempotency_key))
            )
        )
        return PendingRenewal(
            order_id=order.id,
            subscription_id=subscription.id,
            owner_id=subscription.user_id,
            panel_id=subscription.remnawave_user_id,
            order_status=order.status,
            claimed_at=pin.created_at,
            pinned_expire_at=pin.renew_expire_at,
            added_days=pin.renew_added_days,
            paid_expire_at=subscription.expire_at,
            has_committed_term=has_segment
            or order.fulfilled_at is not None
            or order.fulfilled_subscription_id is not None,
            identity_matches=(
                order.purchase_type is PurchaseType.RENEW
                and not order.is_test
                and order.user_id == subscription.user_id
                and subscription.status is not SubscriptionStatus.DELETED
                and target is not None
                and target.user_id == subscription.user_id
                and target.remnawave_user_id == subscription.remnawave_user_id
            ),
        )

    async def was_resolved(
        self, order_id: int, claimed_at: datetime, pinned_expire_at: datetime
    ) -> bool:
        row = await self.session.get(RenewalPinResolution, (order_id, claimed_at))
        return row is not None and row.pinned_expire_at == pinned_expire_at

    async def release(
        self,
        pending: PendingRenewal,
        *,
        before: RenewalPanelEvidence,
        after: RenewalPanelEvidence,
        action: RenewalResolutionAction,
        reason: str,
        now: datetime,
    ) -> None:
        # Re-read while holding the same transaction and profile lock.
        if await self.pending(pending.order_id, lock=True) != pending:
            raise ValueError("Renewal claim changed during reconciliation")
        if (
            pending.order_status not in TERMINAL_RENEWAL_STATUSES
            or not pending.identity_matches
            or pending.has_committed_term
        ):
            raise ValueError("Only a terminal unfulfilled matching renewal can be released")
        key = await self.session.scalar(
            select(Transaction.idempotency_key).where(Transaction.id == pending.order_id)
        )
        if key is None:
            raise ValueError("Renewal order disappeared")
        self.session.add(
            RenewalPinResolution(
                order_id=pending.order_id,
                claimed_at=pending.claimed_at,
                subscription_id=pending.subscription_id,
                owner_id=pending.owner_id,
                panel_id=pending.panel_id,
                order_status=pending.order_status.value,
                pinned_expire_at=pending.pinned_expire_at,
                pinned_added_days=pending.added_days,
                paid_expire_at=pending.paid_expire_at,
                panel_expire_before=before.expire_at,
                panel_expire_after=after.expire_at,
                panel_status_after=after.status,
                observed_reset_at=after.reset_at,
                used_before=before.used_bytes,
                used_after=after.used_bytes,
                action=action,
                reason=reason,
                resolved_at=now,
            )
        )
        pin = SubscriptionPurchaseIdempotency
        removed = await self.session.execute(
            delete(pin)
            .where(
                pin.key == key,
                pin.created_at == pending.claimed_at,
                pin.subscription_id.is_(None),
                pin.renew_expire_at == pending.pinned_expire_at,
                pin.renew_subscription_id == pending.subscription_id,
            )
            .returning(pin.key)
        )
        if removed.scalar_one_or_none() is None:
            raise ValueError("Renewal claim disappeared during reconciliation")
        await self.session.flush()
