from datetime import datetime, timedelta
from typing import Final, Optional, cast

from sqlalchemy import CursorResult, delete, exists, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.addon_grant_idempotency import AddOnGrantIdempotency
from app.core.db.models.credit_segment import CreditSegment
from app.core.db.models.renewal_pin_resolution import RenewalPinResolution
from app.core.db.models.subscription import Subscription
from app.core.db.models.subscription_purchase_idempotency import SubscriptionPurchaseIdempotency
from app.core.db.models.transaction import Transaction
from app.core.db.timestamp import NOW_FUNC
from app.core.enums import SubscriptionStatus, TransactionStatus
from app.core.error_codes import ErrorCode
from app.modules.subscriptions.domain import OrderNotPaidError, SupersededError

# Must exceed the longest webhook-resend window of any payment provider: a
# replay of a deleted key is a fresh claim, provisioned a second time.
IDEMPOTENCY_KEY_RETENTION_DAYS: Final[int] = 7

_UNDONE_ORDER_STATUSES: Final[frozenset[TransactionStatus]] = frozenset(
    {TransactionStatus.REFUNDED, TransactionStatus.FAILED, TransactionStatus.CANCELED}
)


def _claim_lost(key: str) -> SupersededError:
    return SupersededError(
        f"Purchase claim '{key}' was taken over by another attempt",
        code=ErrorCode.PURCHASE_SUPERSEDED,
    )


class PurchaseIdempotencyRepository:
    """Keys that make a purchase or add-on grant land once across retries."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def claim(self, key: str, *, stale_after: timedelta) -> Optional[datetime]:
        """Returns the claim's token (its created_at), or None when another attempt holds it."""
        await self._assert_order_paid(key)
        inserted = await self.session.execute(
            pg_insert(SubscriptionPurchaseIdempotency)
            .values(key=key, subscription_id=None)
            .on_conflict_do_nothing(index_elements=["key"])
            .returning(SubscriptionPurchaseIdempotency.created_at)
        )
        token = inserted.scalar_one_or_none()
        if token is None:
            # an attempt killed mid-purchase never released its key; the database
            # clock decides staleness, so app clock skew can't reclaim a live claim
            reclaimed = await self.session.execute(
                update(SubscriptionPurchaseIdempotency)
                .where(
                    SubscriptionPurchaseIdempotency.key == key,
                    SubscriptionPurchaseIdempotency.subscription_id.is_(None),
                    SubscriptionPurchaseIdempotency.renew_expire_at.is_(None),
                    SubscriptionPurchaseIdempotency.created_at < NOW_FUNC - stale_after,
                )
                .values(created_at=NOW_FUNC)
                .returning(SubscriptionPurchaseIdempotency.created_at)
            )
            token = reclaimed.scalar_one_or_none()
        await self.session.flush()
        return token

    async def check_claim(self, key: str, token: Optional[datetime]) -> Optional[int]:
        await self._assert_order_paid(key)
        return await self.lock(key, token)

    async def resolved_terminal_renewal(self, key: str) -> bool:
        # Replay of a completed *unfulfilled* refund is a no-op, not another
        # shortening. A new late payment with a pin/segment must be handled anew.
        pin = SubscriptionPurchaseIdempotency
        return bool(
            await self.session.scalar(
                select(
                    exists().where(
                        Transaction.idempotency_key == key,
                        Transaction.status == TransactionStatus.REFUNDED,
                        Transaction.fulfilled_at.is_(None),
                        Transaction.fulfilled_subscription_id.is_(None),
                        exists().where(RenewalPinResolution.order_id == Transaction.id),
                        ~exists().where(pin.key == key),
                        ~exists().where(CreditSegment.payment_key == key),
                    )
                )
            )
        )

    async def find_claim_token(self, key: str) -> Optional[datetime]:
        token: Optional[datetime] = await self.session.scalar(
            select(SubscriptionPurchaseIdempotency.created_at).where(
                SubscriptionPurchaseIdempotency.key == key
            )
        )
        return token

    async def find_subscription_id(self, key: str) -> Optional[int]:
        row = await self.session.get(SubscriptionPurchaseIdempotency, key)
        return row.subscription_id if row is not None else None

    async def link(self, key: str, subscription_id: int, token: Optional[datetime]) -> None:
        await self._assert_order_paid(key)
        result = await self.session.execute(
            update(SubscriptionPurchaseIdempotency)
            .where(
                SubscriptionPurchaseIdempotency.key == key,
                SubscriptionPurchaseIdempotency.created_at == token,
            )
            .values(subscription_id=subscription_id)
            .execution_options(synchronize_session=False)
        )
        if cast(CursorResult, result).rowcount == 0:
            raise _claim_lost(key)
        await self.session.flush()

    async def find_pending_renew_expire_at(self, key: str) -> Optional[datetime]:
        row = await self.session.get(SubscriptionPurchaseIdempotency, key)
        if row is None or row.subscription_id is not None:
            return None
        return row.renew_expire_at

    async def find_renew_added_days(self, key: str) -> Optional[int]:
        row = await self.session.get(SubscriptionPurchaseIdempotency, key)
        return row.renew_added_days if row is not None else None

    async def find_pending_renew_added_days(self, key: str) -> Optional[int]:
        row = await self.session.get(SubscriptionPurchaseIdempotency, key)
        if row is None or row.subscription_id is not None:
            return None
        return row.renew_added_days

    async def find_pending_renew_anchor_day(self, key: str) -> Optional[int]:
        row = await self.session.get(SubscriptionPurchaseIdempotency, key)
        if row is None or row.subscription_id is not None:
            return None
        return row.renew_anchor_day

    async def find_pending_renew_subscription_id(self, key: str) -> Optional[int]:
        row = await self.session.get(SubscriptionPurchaseIdempotency, key)
        if row is None or row.subscription_id is not None:
            return None
        return row.renew_subscription_id

    async def pin_renew_expire_at(
        self,
        key: str,
        expire_at: datetime,
        added_days: int,
        anchor_day: Optional[int],
        token: Optional[datetime],
        *,
        subscription_id: int,
        replacing: Optional[datetime] = None,
    ) -> bool:
        """False when another attempt holding the same claim pinned first: its pin
        stands, read it again."""
        # pinned before the panel write: an attempt that lost its claim must not write at all
        result = await self.session.execute(
            update(SubscriptionPurchaseIdempotency)
            .where(
                SubscriptionPurchaseIdempotency.key == key,
                SubscriptionPurchaseIdempotency.created_at == token,
                SubscriptionPurchaseIdempotency.subscription_id.is_(None),
                SubscriptionPurchaseIdempotency.renew_expire_at.is_not_distinct_from(replacing),
            )
            .values(
                renew_expire_at=expire_at,
                renew_added_days=added_days,
                renew_anchor_day=anchor_day,
                renew_subscription_id=subscription_id,
            )
            .execution_options(synchronize_session=False)
        )
        if cast(CursorResult, result).rowcount == 0:
            # refreshed: the find_pending_* reads that follow see the winner's pin
            row = await self.session.get(
                SubscriptionPurchaseIdempotency, key, populate_existing=True
            )
            if row is None or row.created_at != token or row.subscription_id is not None:
                raise _claim_lost(key)
            return False
        await self.session.flush()
        return True

    async def lock(self, key: str, token: Optional[datetime]) -> Optional[int]:
        """Serializes completion of one purchase; returns its subscription id if
        another attempt already finished it, refuses if this attempt lost its claim."""
        row = await self.session.scalar(
            select(SubscriptionPurchaseIdempotency)
            .where(SubscriptionPurchaseIdempotency.key == key)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if row is not None and row.subscription_id is not None:
            return row.subscription_id
        if row is None or row.created_at != token:
            raise _claim_lost(key)
        return None

    async def _assert_order_paid(self, key: str) -> None:
        # the row lock serializes with a refund's status write: a refund either
        # lands first and is seen here, or waits for this purchase to commit.
        # Promocode and referral grants carry keys with no order behind them.
        status = await self.session.scalar(
            select(Transaction.status).where(Transaction.idempotency_key == key).with_for_update()
        )
        if status in _UNDONE_ORDER_STATUSES:
            raise OrderNotPaidError(
                f"Order '{key}' is {status.value}, not provisioning it",
                code=ErrorCode.PAYMENT_ORDER_NOT_FULFILLABLE,
            )

    async def release(self, key: str, token: datetime) -> None:
        # a linked key belongs to a finished purchase: an attempt that failed after
        # reclaiming it must not erase that link. A pinned one is kept so a retry
        # re-applies the pin instead of extending again
        await self.session.execute(
            delete(SubscriptionPurchaseIdempotency).where(
                SubscriptionPurchaseIdempotency.key == key,
                SubscriptionPurchaseIdempotency.subscription_id.is_(None),
                SubscriptionPurchaseIdempotency.renew_expire_at.is_(None),
                SubscriptionPurchaseIdempotency.created_at == token,
            )
        )
        await self.session.flush()

    async def delete_stale(self, cutoff: datetime) -> tuple[int, int]:
        pin = SubscriptionPurchaseIdempotency
        unresolved_managed = (
            pin.subscription_id.is_(None)
            & pin.renew_expire_at.is_not(None)
            & exists().where(
                Subscription.id == pin.renew_subscription_id,
                Subscription.traffic_cycle_anchor_at.is_not(None),
                Subscription.status != SubscriptionStatus.DELETED,
            )
        )
        purchase = await self.session.execute(
            delete(pin).where(pin.created_at < cutoff, ~unresolved_managed)
        )
        addon = await self.session.execute(
            delete(AddOnGrantIdempotency).where(AddOnGrantIdempotency.created_at < cutoff)
        )
        return cast(CursorResult, purchase).rowcount, cast(CursorResult, addon).rowcount
