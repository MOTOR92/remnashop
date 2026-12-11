from datetime import date, datetime, timedelta, tzinfo
from decimal import Decimal
from typing import Any, Final, Optional, cast

from sqlalchemy import (
    ColumnElement,
    CursorResult,
    DateTime,
    Numeric,
    and_,
    case,
    exists,
    false,
    func,
    literal,
    literal_column,
    or_,
    select,
    type_coerce,
    update,
)
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.constants import DEFAULT_PAGE_SIZE, INT32_MAX, TIMEZONE, ZERO_AMOUNT
from app.core.db.filters import customer_rows, in_ids
from app.core.db.models.subscription_purchase_idempotency import SubscriptionPurchaseIdempotency
from app.core.db.models.transaction import Transaction
from app.core.db.timestamp import NOW_FUNC
from app.core.enums import (
    Currency,
    FulfillmentHold,
    PaymentGatewayType,
    PaymentMethodKind,
    PurchaseChannel,
    PurchaseType,
    TransactionStatus,
)
from app.core.error_codes import ErrorCode
from app.core.exceptions import NotFoundError
from app.modules.subscriptions import (
    IDEMPOTENCY_KEY_RETENTION_DAYS,
    PlanSnapshot,
)
from app.modules.transactions.dto import CreateTransactionDto, DailyPaidDto, TransactionDto

# Test orders never provision a subscription and must stay out of every
# revenue/analytics/reconciliation query, and out of the admin order list.
_NOT_TEST: Final[ColumnElement[bool]] = Transaction.is_test.is_(False)

# Must stay inside the idempotency-key retention: past it, a key-less order
# looks unprovisioned and a redispatch would provision it a second time.
RECONCILE_WINDOW: Final[timedelta] = timedelta(days=IDEMPOTENCY_KEY_RETENTION_DAYS - 1)


def _search_filter(search: str, *, search_staff: bool) -> ColumnElement[bool]:
    email_match: ColumnElement[bool] = Transaction.customer_email.icontains(search, autoescape=True)
    if not search_staff:
        # a staff order's email is hidden from this caller; matching it would be an oracle
        email_match = and_(email_match, customer_rows(Transaction.user_id))
    search_filters: list[ColumnElement[bool]] = [
        Transaction.external_payment_id.icontains(search, autoescape=True),
        email_match,
        # the key inlined, not bound: ix_transactions_plan_name_trgm is on
        # `plan_snapshot ->> 'name'`, which a generic plan's `->> $1` doesn't match
        Transaction.plan_snapshot.op("->>")(literal_column("'name'")).icontains(
            search, autoescape=True
        ),
    ]
    # id/user_id are Integer; a longer digit string would overflow asyncpg
    if search.isascii() and search.isdigit() and int(search) <= INT32_MAX:
        search_filters += [
            Transaction.id == int(search),
            Transaction.user_id == int(search),
        ]

    return or_(*search_filters)


def _order_filters(
    *,
    status: Optional[TransactionStatus] = None,
    gateway_type: Optional[PaymentGatewayType] = None,
    purchase_type: Optional[PurchaseType] = None,
    created_from: Optional[datetime] = None,
    created_to: Optional[datetime] = None,
    search: Optional[str] = None,
    user_id: Optional[int] = None,
    unfulfilled: bool = False,
    search_staff: bool = True,
) -> list[ColumnElement[bool]]:
    filters: list[ColumnElement[bool]] = [_NOT_TEST]
    if user_id is not None:
        filters.append(Transaction.user_id == user_id)
    if status is not None:
        filters.append(Transaction.status == status)
    if unfulfilled:
        # paid, but no subscription recorded for it yet
        filters += [
            Transaction.status == TransactionStatus.PAID,
            Transaction.fulfilled_at.is_(None),
        ]
    if gateway_type is not None:
        filters.append(Transaction.gateway_type == gateway_type)
    if purchase_type is not None:
        filters.append(Transaction.purchase_type == purchase_type)
    if created_from is not None:
        filters.append(Transaction.created_at >= created_from)
    if created_to is not None:
        filters.append(Transaction.created_at < created_to)
    if search:
        filters.append(_search_filter(search, search_staff=search_staff))
    return filters


# typed for its PAID rows, which always have it (ck_transactions_paid_has_paid_at)
PAID_AT: Final[ColumnElement[datetime]] = type_coerce(Transaction.paid_at, DateTime(timezone=True))
# an order without the key predates trials being sold
_IS_TRIAL_ORDER: Final[ColumnElement[bool]] = func.coalesce(
    Transaction.plan_snapshot["is_trial"].as_boolean(), false()
)


class TransactionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    def _to_dto(self, row: Transaction) -> TransactionDto:
        return TransactionDto(
            id=row.id,
            user_id=row.user_id,
            plan_id=row.plan_id,
            plan_snapshot=PlanSnapshot.from_json(dict(row.plan_snapshot)),
            previous_plan_snapshot=(
                PlanSnapshot.from_json(dict(row.previous_plan_snapshot))
                if row.previous_plan_snapshot is not None
                else None
            ),
            duration_days=row.duration_days,
            currency=row.currency,
            purchase_type=row.purchase_type,
            channel=row.channel,
            target_subscription_id=row.target_subscription_id,
            gateway_type=row.gateway_type,
            external_payment_id=row.external_payment_id,
            gateway_account=row.gateway_account,
            payment_method=row.payment_method,
            status=row.status,
            base_price=row.base_price,
            discount_percent=row.discount_percent,
            plan_discount_percent=row.plan_discount_percent,
            markup_percent=row.markup_percent,
            method_markup_percent=row.method_markup_percent,
            min_amount_raise=row.min_amount_raise,
            change_credit=row.change_credit,
            discount_source=row.discount_source,
            final_price=row.final_price,
            anchor_base_price=row.anchor_base_price,
            anchor_final_price=row.anchor_final_price,
            discount_promocode_id=row.discount_promocode_id,
            discount_from_promocode=row.discount_from_promocode,
            customer_email=row.customer_email,
            idempotency_key=row.idempotency_key,
            expires_at=row.expires_at,
            fulfilled_at=row.fulfilled_at,
            fulfilled_subscription_id=row.fulfilled_subscription_id,
            added_days=row.added_days,
            paid_at=row.paid_at,
            is_test=row.is_test,
            recurring_consent_id=row.recurring_consent_id,
            is_recurring=row.is_recurring,
            yookassa_receipt_vat_code=row.yookassa_receipt_vat_code,
            saved_payment_method_id=row.saved_payment_method_id,
            payment_method_shop_id=row.payment_method_shop_id,
            fulfillment_hold=row.fulfillment_hold,
            fulfillment_approved=row.fulfillment_approved,
            purchase_discount_returned=row.purchase_discount_returned,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    async def create(self, data: CreateTransactionDto) -> TransactionDto:
        row = Transaction(
            user_id=data.user_id,
            plan_id=data.plan_id,
            plan_snapshot=data.plan_snapshot.to_json(),
            previous_plan_snapshot=(
                data.previous_plan_snapshot.to_json()
                if data.previous_plan_snapshot is not None
                else None
            ),
            duration_days=data.duration_days,
            currency=data.currency,
            purchase_type=data.purchase_type,
            channel=data.channel,
            target_subscription_id=data.target_subscription_id,
            gateway_type=data.gateway_type,
            gateway_account=data.gateway_account,
            payment_method=data.payment_method,
            base_price=data.base_price,
            discount_percent=data.discount_percent,
            plan_discount_percent=data.plan_discount_percent,
            markup_percent=data.markup_percent,
            method_markup_percent=data.method_markup_percent,
            min_amount_raise=data.min_amount_raise,
            change_credit=data.change_credit,
            discount_source=data.discount_source,
            final_price=data.final_price,
            anchor_base_price=data.anchor_base_price,
            anchor_final_price=data.anchor_final_price,
            discount_promocode_id=data.discount_promocode_id,
            discount_from_promocode=data.discount_from_promocode,
            customer_email=data.customer_email,
            idempotency_key=data.idempotency_key,
            expires_at=data.expires_at,
            is_test=data.is_test,
            recurring_consent_id=data.recurring_consent_id,
            is_recurring=data.is_recurring,
            yookassa_receipt_vat_code=data.yookassa_receipt_vat_code,
        )
        self.session.add(row)
        await self.session.flush()
        return self._to_dto(row)

    async def get_by_id(self, order_id: int) -> TransactionDto:
        row = await self.session.get(Transaction, order_id)
        if row is None:
            raise NotFoundError(
                f"Transaction '{order_id}' not found", code=ErrorCode.PAYMENT_ORDER_NOT_FOUND
            )
        return self._to_dto(row)

    async def get_by_id_for_update(self, order_id: int) -> TransactionDto:
        row = await self.session.get(
            Transaction, order_id, with_for_update=True, populate_existing=True
        )
        if row is None:
            raise NotFoundError(
                f"Transaction '{order_id}' not found", code=ErrorCode.PAYMENT_ORDER_NOT_FOUND
            )
        return self._to_dto(row)

    async def find_by_idempotency_key(
        self, key: str, *, gateway_type: Optional[PaymentGatewayType] = None
    ) -> Optional[TransactionDto]:
        filters = [Transaction.idempotency_key == key]
        if gateway_type is not None:
            filters.append(Transaction.gateway_type == gateway_type)
        row = await self.session.scalar(select(Transaction).where(*filters))
        return self._to_dto(row) if row is not None else None

    async def find_by_external_payment_id(
        self, external_id: str, *, gateway_type: Optional[PaymentGatewayType] = None
    ) -> Optional[TransactionDto]:
        # external_payment_id is unique per gateway only; two providers can
        # issue the same id
        filters = [Transaction.external_payment_id == external_id]
        if gateway_type is not None:
            filters.append(Transaction.gateway_type == gateway_type)
        row = await self.session.scalar(select(Transaction).where(*filters))
        return self._to_dto(row) if row is not None else None

    async def has_paid_order_outside_stars(self, user_id: int) -> bool:
        stmt = select(
            exists().where(
                Transaction.user_id == user_id,
                Transaction.status == TransactionStatus.PAID,
                Transaction.final_price > 0,
                Transaction.gateway_type != PaymentGatewayType.TELEGRAM_STARS,
                Transaction.is_test.is_(False),
            )
        )
        return bool(await self.session.scalar(stmt))

    async def count_paid_orders(self, user_id: int) -> int:
        # money actually taken: refunded, free and test orders are no purchase
        stmt = (
            select(func.count())
            .select_from(Transaction)
            .where(
                Transaction.user_id == user_id,
                Transaction.status == TransactionStatus.PAID,
                Transaction.final_price > 0,
                _NOT_TEST,
            )
        )
        return int(await self.session.scalar(stmt))

    async def has_newer_order(
        self, user_id: int, channel: PurchaseChannel, after_order_id: int
    ) -> bool:
        stmt = select(
            exists().where(
                Transaction.user_id == user_id,
                Transaction.channel == channel,
                Transaction.id > after_order_id,
                Transaction.is_test.is_(False),
            )
        )
        return bool(await self.session.scalar(stmt))

    async def has_later_paid_order(self, subscription_id: int, after: datetime) -> bool:
        stmt = select(
            exists().where(
                Transaction.target_subscription_id == subscription_id,
                Transaction.status == TransactionStatus.PAID,
                Transaction.created_at > after,
            )
        )
        return bool(await self.session.scalar(stmt))

    async def mark_status(
        self,
        order_id: int,
        status: TransactionStatus,
        *,
        external_payment_id: Optional[str] = None,
    ) -> TransactionDto:
        row = await self.session.get(Transaction, order_id)
        if row is None:
            raise NotFoundError(
                f"Transaction '{order_id}' not found", code=ErrorCode.PAYMENT_ORDER_NOT_FOUND
            )
        row.status = status
        if status is TransactionStatus.PAID:
            # in SQL, as mark_status_if: a concurrent move to PAID can't move it
            row.paid_at = func.coalesce(Transaction.paid_at, NOW_FUNC)
        if external_payment_id is not None:
            row.external_payment_id = external_payment_id
        await self.session.flush()
        await self.session.refresh(row)
        return self._to_dto(row)

    async def mark_status_if(
        self,
        order_id: int,
        status: TransactionStatus,
        *,
        current: frozenset[TransactionStatus],
        external_payment_id: Optional[str] = None,
    ) -> bool:
        # conditional in SQL so a status that landed meanwhile (e.g. PAID) wins
        values: dict[str, Any] = {"status": status, "updated_at": NOW_FUNC}
        if status is TransactionStatus.PAID:
            values["paid_at"] = func.coalesce(Transaction.paid_at, NOW_FUNC)
        if external_payment_id is not None:
            values["external_payment_id"] = external_payment_id
        result = await self.session.execute(
            update(Transaction)
            .where(Transaction.id == order_id, Transaction.status.in_(current))
            .values(**values)
        )
        return cast(CursorResult, result).rowcount > 0

    async def cancel_own_pending(self, order_id: int, user_id: int) -> Optional[TransactionDto]:
        row = await self.session.scalar(
            update(Transaction)
            .where(
                Transaction.id == order_id,
                Transaction.user_id == user_id,
                Transaction.is_recurring.is_(False),
                Transaction.status == TransactionStatus.PENDING,
            )
            .values(status=TransactionStatus.CANCELED, updated_at=NOW_FUNC)
            .returning(Transaction)
        )
        return self._to_dto(row) if row is not None else None

    async def list_expired_pending(self, cutoff: datetime) -> list[TransactionDto]:
        rows = await self.session.scalars(
            select(Transaction).where(
                Transaction.status == TransactionStatus.PENDING,
                Transaction.expires_at <= cutoff,
            )
        )
        return [self._to_dto(row) for row in rows.all()]

    async def cancel_expired_pending(
        self, cutoff: datetime, ids: list[int]
    ) -> list[TransactionDto]:
        rows = await self.session.scalars(
            update(Transaction)
            .where(
                in_ids(Transaction.id, ids),
                Transaction.status == TransactionStatus.PENDING,
                Transaction.expires_at <= cutoff,
                Transaction.is_recurring.is_(False),
            )
            .values(status=TransactionStatus.CANCELED, updated_at=NOW_FUNC)
            .returning(Transaction)
        )
        return [self._to_dto(row) for row in rows.all()]

    async def list_paid_awaiting_reconciliation(
        self, cutoff: datetime, *, since: datetime, include_held: bool = False
    ) -> list[TransactionDto]:
        conditions = [
            Transaction.status == TransactionStatus.PAID,
            _NOT_TEST,
            Transaction.fulfilled_at.is_(None),
            Transaction.paid_at <= cutoff,
        ]
        if include_held:
            # a held order waits for an admin however long ago it was paid
            conditions.append(
                or_(Transaction.paid_at >= since, Transaction.fulfillment_hold.is_not(None))
            )
        else:
            conditions += [Transaction.paid_at >= since, Transaction.fulfillment_hold.is_(None)]
        rows = (await self.session.scalars(select(Transaction).where(*conditions))).all()
        return [self._to_dto(row) for row in rows]

    async def approve_fulfillment(self, transaction_id: int) -> None:
        await self.session.execute(
            update(Transaction)
            .where(Transaction.id == transaction_id)
            .values(fulfillment_hold=None, fulfillment_approved=True, updated_at=NOW_FUNC)
        )

    async def mark_discount_returned(self, idempotency_key: str) -> None:
        await self.session.execute(
            update(Transaction)
            .where(Transaction.idempotency_key == idempotency_key)
            .values(purchase_discount_returned=True, updated_at=NOW_FUNC)
        )

    async def set_fulfillment_hold(self, transaction_id: int, hold: FulfillmentHold) -> bool:
        # conditional: an admin's approval or an issue that got in first stays
        result = await self.session.execute(
            update(Transaction)
            .where(
                Transaction.id == transaction_id,
                Transaction.status == TransactionStatus.PAID,
                Transaction.fulfilled_at.is_(None),
                Transaction.fulfillment_approved.is_(False),
            )
            .values(fulfillment_hold=hold, updated_at=NOW_FUNC)
            .execution_options(synchronize_session=False)
        )
        return cast(CursorResult, result).rowcount > 0

    async def clear_fulfillment_hold(self, transaction_id: int) -> None:
        await self.session.execute(
            update(Transaction)
            .where(Transaction.id == transaction_id)
            .values(fulfillment_hold=None, updated_at=NOW_FUNC)
        )

    async def mark_fulfilled_by_key(
        self, idempotency_key: str, subscription_id: int
    ) -> Optional[TransactionDto]:
        return await self._mark_fulfilled_where(
            Transaction.idempotency_key == idempotency_key, subscription_id
        )

    async def set_added_days(self, idempotency_key: str, added_days: int) -> None:
        await self.session.execute(
            update(Transaction)
            .where(Transaction.idempotency_key == idempotency_key, Transaction.added_days.is_(None))
            .values(added_days=added_days)
        )

    async def mark_fulfilled(self, order_id: int, subscription_id: int) -> Optional[TransactionDto]:
        return await self._mark_fulfilled_where(Transaction.id == order_id, subscription_id)

    async def _mark_fulfilled_where(
        self, condition: ColumnElement[bool], subscription_id: int
    ) -> Optional[TransactionDto]:
        """The order it marked; None when it was already fulfilled."""
        row = await self.session.scalar(
            update(Transaction)
            .where(condition, Transaction.fulfilled_at.is_(None))
            .values(
                fulfilled_at=NOW_FUNC,
                fulfilled_subscription_id=subscription_id,
                # issued, by whatever path: nothing waits for an admin any more
                fulfillment_hold=None,
            )
            .returning(Transaction)
        )
        return self._to_dto(row) if row is not None else None

    async def remember_payment_method(
        self, order_id: int, payment_method_id: Optional[str], shop_id: Optional[str]
    ) -> None:
        if not payment_method_id or not shop_id:
            return
        await self.session.execute(
            update(Transaction)
            .where(
                Transaction.id == order_id,
                Transaction.recurring_consent_id.is_not(None),
                Transaction.is_test.is_(False),
                Transaction.gateway_type == PaymentGatewayType.YOOKASSA,
            )
            .values(
                saved_payment_method_id=payment_method_id,
                payment_method_shop_id=shop_id,
            )
        )

    async def fill_payment_method(self, order_id: int, method: PaymentMethodKind) -> None:
        # a method chosen at checkout stays: it is what the customer picked
        await self.session.execute(
            update(Transaction)
            .where(Transaction.id == order_id, Transaction.payment_method.is_(None))
            .values(payment_method=method)
        )

    async def list_paid_by_user(self, user_id: int) -> list[TransactionDto]:
        rows = await self.session.scalars(
            select(Transaction)
            .where(Transaction.user_id == user_id, Transaction.status == TransactionStatus.PAID)
            .order_by(Transaction.paid_at, Transaction.id)
        )
        return [self._to_dto(row) for row in rows]

    async def lock_status_by_idempotency_key(self, key: str) -> Optional[TransactionStatus]:
        # serializes with a refund's status write, so a reward can't land after it
        status: Optional[TransactionStatus] = await self.session.scalar(
            select(Transaction.status).where(Transaction.idempotency_key == key).with_for_update()
        )
        return status

    async def count_open_new_orders(
        self,
        user_id: int,
        now: datetime,
        *,
        exclude_key: Optional[str] = None,
        trial_only: bool = False,
    ) -> int:
        conditions = [
            _NOT_TEST,
            Transaction.user_id == user_id,
            Transaction.purchase_type == PurchaseType.NEW,
        ]
        if trial_only:
            conditions.append(_IS_TRIAL_ORDER.is_(True))
        if exclude_key is not None:
            conditions.append(Transaction.idempotency_key != exclude_key)
        count = await self.session.scalar(
            select(func.count())
            .select_from(Transaction)
            .where(
                *conditions,
                or_(
                    and_(
                        Transaction.status == TransactionStatus.PENDING,
                        Transaction.expires_at > now,
                    ),
                    and_(
                        Transaction.status == TransactionStatus.PAID,
                        Transaction.fulfilled_subscription_id.is_(None),
                        # older paid orders are past reconcile and no longer turn
                        # into a subscription on their own
                        Transaction.paid_at >= now - RECONCILE_WINDOW,
                        # provisioned but not yet linked by the reconcile sweep
                        ~exists().where(
                            SubscriptionPurchaseIdempotency.key == Transaction.idempotency_key,
                            SubscriptionPurchaseIdempotency.subscription_id.is_not(None),
                        ),
                    ),
                ),
            )
        )
        return count or 0

    async def fail_unpaid_free_order(self, idempotency_key: str) -> Optional[TransactionDto]:
        row = await self.session.scalar(
            update(Transaction)
            .where(
                Transaction.idempotency_key == idempotency_key,
                Transaction.status == TransactionStatus.PAID,
                Transaction.final_price == 0,
                Transaction.fulfilled_subscription_id.is_(None),
            )
            .values(status=TransactionStatus.FAILED, updated_at=NOW_FUNC)
            .returning(Transaction)
        )
        return self._to_dto(row) if row is not None else None

    async def list_paginated(
        self,
        *,
        status: Optional[TransactionStatus] = None,
        gateway_type: Optional[PaymentGatewayType] = None,
        purchase_type: Optional[PurchaseType] = None,
        created_from: Optional[datetime] = None,
        created_to: Optional[datetime] = None,
        search: Optional[str] = None,
        user_id: Optional[int] = None,
        unfulfilled: bool = False,
        before_id: Optional[int] = None,
        search_staff: bool = True,
        page: int = 1,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> tuple[list[TransactionDto], int]:
        filters = _order_filters(
            status=status,
            gateway_type=gateway_type,
            purchase_type=purchase_type,
            created_from=created_from,
            created_to=created_to,
            search=search,
            user_id=user_id,
            unfulfilled=unfulfilled,
            search_staff=search_staff,
        )

        if before_id is not None:
            # same (created_at, id) order as the listing
            cursor_at = (
                select(Transaction.created_at).where(Transaction.id == before_id).scalar_subquery()
            )
            filters.append(
                or_(
                    Transaction.created_at < cursor_at,
                    and_(Transaction.created_at == cursor_at, Transaction.id < before_id),
                )
            )

        count_stmt = select(func.count()).select_from(Transaction).where(*filters)
        total = await self.session.scalar(count_stmt)

        stmt = (
            select(Transaction)
            .where(*filters)
            .order_by(Transaction.created_at.desc(), Transaction.id.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        rows = (await self.session.scalars(stmt)).all()
        return [self._to_dto(row) for row in rows], int(total or 0)

    async def summarize(
        self,
        *,
        status: Optional[TransactionStatus] = None,
        gateway_type: Optional[PaymentGatewayType] = None,
        purchase_type: Optional[PurchaseType] = None,
        created_from: Optional[datetime] = None,
        created_to: Optional[datetime] = None,
        search: Optional[str] = None,
        user_id: Optional[int] = None,
        subscription_id: Optional[int] = None,
        unfulfilled: bool = False,
        search_staff: bool = True,
    ) -> list[tuple[TransactionStatus, int, Decimal, Decimal]]:
        filters = _order_filters(
            status=status,
            gateway_type=gateway_type,
            purchase_type=purchase_type,
            created_from=created_from,
            created_to=created_to,
            search=search,
            user_id=user_id,
            unfulfilled=unfulfilled,
            search_staff=search_staff,
        )
        if subscription_id is not None:
            # until it's fulfilled a RENEW or CHANGE order knows only its target
            filters.append(
                func.coalesce(
                    Transaction.fulfilled_subscription_id, Transaction.target_subscription_id
                )
                == subscription_id
            )
        stmt = (
            select(
                Transaction.status,
                func.count(),
                func.sum(Transaction.anchor_final_price),
                func.sum(Transaction.anchor_base_price),
            )
            .where(*filters)
            .group_by(Transaction.status)
        )
        rows = (await self.session.execute(stmt)).tuples()
        return list(rows.all())

    async def rescale_anchor_amounts(self, factor: Decimal) -> None:
        exact = _exact(factor)
        await self.session.execute(
            update(Transaction).values(
                anchor_base_price=func.round(Transaction.anchor_base_price * exact, 2),
                anchor_final_price=func.round(Transaction.anchor_final_price * exact, 2),
            )
        )

    async def count_unrated_anchor_amounts(self) -> dict[Currency, int]:
        stmt = (
            select(Transaction.currency, func.count())
            .where(Transaction.anchor_unrated.is_(True))
            .group_by(Transaction.currency)
        )
        return dict((await self.session.execute(stmt)).tuples().all())

    async def rate_unrated_anchor_amounts(self, currency: Currency, factor: Decimal) -> None:
        exact = _exact(factor)
        await self.session.execute(
            update(Transaction)
            .where(Transaction.anchor_unrated.is_(True), Transaction.currency == currency)
            .values(
                anchor_base_price=func.round(Transaction.base_price * exact, 2),
                anchor_final_price=func.round(Transaction.final_price * exact, 2),
                anchor_unrated=False,
            )
        )

    async def count_anchor_amounts(self) -> int:
        return await self.session.scalar(select(func.count()).select_from(Transaction)) or 0

    async def list_gateway_types(self) -> list[PaymentGatewayType]:
        rows = await self.session.scalars(
            select(Transaction.gateway_type)
            .where(_NOT_TEST)
            .distinct()
            .order_by(Transaction.gateway_type)
        )
        # a free order went through no gateway
        return [gateway for gateway in rows if gateway is not None]

    async def sum_paid_anchor_amount_by_user_ids(self, user_ids: list[int]) -> Decimal:
        total = await self.session.scalar(
            select(func.sum(Transaction.anchor_final_price)).where(
                in_ids(Transaction.user_id, user_ids),
                Transaction.status == TransactionStatus.PAID,
                _NOT_TEST,
            )
        )
        return total or ZERO_AMOUNT

    async def count_and_sum_paid_anchor_amount(
        self, user_ids: list[int], *, paid_from: datetime, paid_to: datetime
    ) -> tuple[int, Decimal]:
        stmt = select(func.count(), func.sum(Transaction.anchor_final_price)).where(
            in_ids(Transaction.user_id, user_ids),
            Transaction.status == TransactionStatus.PAID,
            _NOT_TEST,
            Transaction.paid_at >= paid_from,
            Transaction.paid_at < paid_to,
        )
        count, amount = (await self.session.execute(stmt)).tuples().one()
        return count, amount or ZERO_AMOUNT

    async def sum_paid_promocode_discounts(self) -> tuple[int, Decimal]:
        # (paid orders, discount amount in the anchor currency)
        # the method markup and the gateway-minimum raise sit in final_price, not in the plan's
        price_paid = func.coalesce(
            Transaction.plan_snapshot["price_paid"].astext.cast(Numeric),
            Transaction.final_price,
        )
        plan_share = case(
            (Transaction.final_price == 0, 0),
            else_=Transaction.anchor_final_price
            * price_paid
            / func.nullif(Transaction.final_price, 0),
        )
        stmt = select(
            func.count(),
            # the plan's discount isn't the promocode's
            func.sum(
                Transaction.anchor_base_price * (100 - Transaction.plan_discount_percent) / 100
                - plan_share
            ),
        ).where(
            Transaction.status == TransactionStatus.PAID,
            Transaction.discount_promocode_id.is_not(None),
            _NOT_TEST,
        )
        count, amount = (await self.session.execute(stmt)).tuples().one()
        return count, amount or ZERO_AMOUNT

    async def list_user_ids_with_paid_order(
        self,
        user_ids: list[int],
        *,
        paid_before: Optional[datetime] = None,
        created_before: Optional[datetime] = None,
        trial: Optional[bool] = None,
    ) -> set[int]:
        """`trial` narrows to paid trials (True) or to everything else (False)."""
        if not user_ids:
            return set()
        paid: set[int] = set()
        stmt = select(Transaction.user_id.distinct()).where(
            in_ids(Transaction.user_id, user_ids),
            Transaction.status == TransactionStatus.PAID,
            _NOT_TEST,
        )
        if trial is not None:
            stmt = stmt.where(_IS_TRIAL_ORDER.is_(trial))
        if created_before is not None:
            stmt = stmt.where(Transaction.created_at < created_before)
        if paid_before is not None:
            stmt = stmt.where(Transaction.paid_at < paid_before)
        result = await self.session.execute(stmt)
        paid.update(result.scalars().all())
        return paid

    async def list_user_ids_with_multiple_paid_orders(self, user_ids: list[int]) -> set[int]:
        if not user_ids:
            return set()
        repeat_payers: set[int] = set()
        stmt = (
            select(Transaction.user_id)
            .where(
                in_ids(Transaction.user_id, user_ids),
                Transaction.status == TransactionStatus.PAID,
                _NOT_TEST,
            )
            .group_by(Transaction.user_id)
            .having(func.count() > 1)
        )
        result = await self.session.execute(stmt)
        repeat_payers.update(result.scalars().all())
        return repeat_payers

    async def sum_paid_anchor_amount_per_user(
        self,
        user_ids: Optional[list[int]] = None,
        *,
        created_before: Optional[datetime] = None,
        paid_since: Optional[datetime] = None,
    ) -> dict[int, Decimal]:
        stmt = (
            select(Transaction.user_id, func.sum(Transaction.anchor_final_price))
            .where(Transaction.status == TransactionStatus.PAID, _NOT_TEST)
            .group_by(Transaction.user_id)
        )
        if user_ids is not None:
            stmt = stmt.where(in_ids(Transaction.user_id, user_ids))
        if created_before is not None:
            stmt = stmt.where(Transaction.created_at < created_before)
        if paid_since is not None:
            stmt = stmt.where(Transaction.paid_at >= paid_since)
        return dict((await self.session.execute(stmt)).tuples().all())

    async def count_paid_since(self, since: datetime) -> int:
        return int(
            await self.session.scalar(
                select(func.count()).where(
                    Transaction.status == TransactionStatus.PAID,
                    _NOT_TEST,
                    Transaction.paid_at >= since,
                )
            )
            or 0
        )

    async def count_paid_plan_discounts(
        self, user_id: int, since_by_plan: dict[int, Optional[datetime]]
    ) -> dict[int, int]:
        if not since_by_plan:
            return {}
        per_plan = [
            Transaction.plan_id == plan_id
            if since is None
            else and_(Transaction.plan_id == plan_id, Transaction.created_at >= since)
            for plan_id, since in since_by_plan.items()
        ]
        stmt = (
            select(Transaction.plan_id, func.count())
            .where(
                Transaction.user_id == user_id,
                Transaction.status == TransactionStatus.PAID,
                Transaction.plan_discount_percent > 0,
                _NOT_TEST,
                or_(*per_plan),
            )
            .group_by(Transaction.plan_id)
        )
        rows = (await self.session.execute(stmt)).tuples().all()
        return {plan_id: count for plan_id, count in rows if plan_id is not None}

    async def list_paid_periods(self, user_ids: list[int]) -> list[tuple[int, datetime, int]]:
        periods: list[tuple[int, datetime, int]] = []
        stmt = (
            # what each term really added
            select(
                Transaction.user_id,
                PAID_AT,
                func.coalesce(Transaction.added_days, Transaction.duration_days),
            )
            .where(
                in_ids(Transaction.user_id, user_ids),
                Transaction.status == TransactionStatus.PAID,
                _NOT_TEST,
            )
            .order_by(Transaction.user_id, Transaction.paid_at)
        )
        periods.extend((await self.session.execute(stmt)).tuples().all())
        return periods

    async def first_paid_at_since(self, since: datetime) -> dict[int, datetime]:
        first_paid = func.min(PAID_AT)
        stmt = (
            select(Transaction.user_id, first_paid)
            .where(Transaction.status == TransactionStatus.PAID, _NOT_TEST)
            .group_by(Transaction.user_id)
            .having(first_paid >= since)
        )
        return dict((await self.session.execute(stmt)).tuples().all())

    async def daily_paid_anchor_revenue(
        self, since: datetime, zone: tzinfo = TIMEZONE
    ) -> dict[date, DailyPaidDto]:
        day_col = func.date(func.timezone(str(zone), Transaction.paid_at))
        stmt = (
            select(day_col, func.sum(Transaction.anchor_final_price), func.count())
            .where(
                Transaction.status == TransactionStatus.PAID,
                _NOT_TEST,
                Transaction.paid_at >= since,
            )
            .group_by(day_col)
            .order_by(day_col)
        )
        return {
            day: DailyPaidDto(amount=amount, count=count)
            for day, amount, count in (await self.session.execute(stmt)).tuples()
        }

    async def has_open_manual_order(self, subscription_id: int, now: datetime) -> bool:
        return (
            await self.session.scalar(
                select(Transaction.id)
                .where(
                    Transaction.target_subscription_id == subscription_id,
                    Transaction.is_recurring.is_(False),
                    Transaction.is_test.is_(False),
                    or_(
                        and_(
                            Transaction.status == TransactionStatus.PENDING,
                            Transaction.expires_at > now,
                        ),
                        and_(
                            Transaction.status == TransactionStatus.PAID,
                            Transaction.fulfilled_at.is_(None),
                        ),
                    ),
                )
                .limit(1)
            )
            is not None
        )

    async def has_manual_renewal_since(
        self, subscription_id: int, *, since: datetime, plan_id: Optional[int]
    ) -> bool:
        return (
            await self.session.scalar(
                select(Transaction.id)
                .where(
                    Transaction.fulfilled_subscription_id == subscription_id,
                    Transaction.is_recurring.is_(False),
                    Transaction.status == TransactionStatus.PAID,
                    Transaction.fulfilled_at >= since,
                    Transaction.plan_id == plan_id,
                )
                .limit(1)
            )
            is not None
        )

    async def latest_recurring_order_id(self, subscription_id: int) -> Optional[int]:
        latest: Optional[int] = await self.session.scalar(
            select(Transaction.id)
            .where(
                Transaction.target_subscription_id == subscription_id,
                Transaction.is_recurring.is_(True),
                Transaction.is_test.is_(False),
            )
            .order_by(Transaction.id.desc())
            .limit(1)
        )
        return latest


def _exact(factor: Decimal) -> ColumnElement[Decimal]:
    # bound as the column type, Numeric(10, 2), the factor would be cut to cents
    return literal(factor, Numeric())
