from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest
from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.transaction import Transaction
from app.core.db.uow import UnitOfWork
from app.core.enums import (
    Currency,
    DiscountSource,
    PaymentGatewayType,
    PaymentMethodKind,
    PlanType,
    PromocodeRewardType,
    PurchaseChannel,
    PurchaseType,
    SubscriptionStatus,
    TransactionStatus,
)
from app.core.utils.time import datetime_now
from app.modules.plans.dto import CreatePlanDto
from app.modules.plans.repository import PlanRepository
from app.modules.promocodes.dto import CreatePromocodeDto
from app.modules.promocodes.repository import PromocodeRepository
from app.modules.subscriptions.dto import CreateSubscriptionDto
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.transactions.dto import CreateTransactionDto
from app.modules.transactions.repository import TransactionRepository
from app.modules.users.dto import CreateUserDto
from app.modules.users.repository import UserRepository
from tests.modules.subscriptions.factories import make_plan_snapshot


def _order_dto(*, user_id: int, plan_id: int, idempotency_key: str) -> CreateTransactionDto:
    return CreateTransactionDto(
        channel=PurchaseChannel.CABINET,
        user_id=user_id,
        plan_id=plan_id,
        plan_snapshot=make_plan_snapshot(plan_id=plan_id),
        duration_days=30,
        currency=Currency.RUB,
        purchase_type=PurchaseType.NEW,
        target_subscription_id=None,
        gateway_type=PaymentGatewayType.YOOKASSA,
        base_price=Decimal("500"),
        discount_percent=0,
        discount_source=DiscountSource.NONE,
        final_price=Decimal("500"),
        anchor_base_price=Decimal("500"),
        anchor_final_price=Decimal("500"),
        customer_email=None,
        idempotency_key=idempotency_key,
        expires_at=datetime_now() + timedelta(minutes=30),
    )


async def test_create_and_get_by_id(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        created = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-1")
        )

    fetched = await transaction_repository.get_by_id(created.id)
    assert fetched.status is TransactionStatus.PENDING
    assert fetched.final_price == Decimal("500")
    assert fetched.plan_snapshot.plan_id == plan_id
    assert fetched.plan_snapshot.name == "Basic"


async def test_create_stores_payment_method(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        chosen = await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-sbp"),
                payment_method=PaymentMethodKind.SBP,
            )
        )
        plain = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-plain")
        )

    fetched = await transaction_repository.get_by_id(chosen.id)
    assert fetched.payment_method is PaymentMethodKind.SBP
    assert (await transaction_repository.get_by_id(plain.id)).payment_method is None


async def test_plan_deletion_nulls_plan_id_but_keeps_the_snapshot(
    transaction_repository: TransactionRepository,
    plan_repository: PlanRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    # purchase_subscription_task provisions from plan_snapshot alone, even for
    # a PAID order not yet provisioned, so deleting the plan is safe
    async with uow:
        created = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-snapshot")
        )
        await transaction_repository.mark_status(created.id, TransactionStatus.PAID)

    await plan_repository.delete(plan_id)

    fetched = await transaction_repository.get_by_id(created.id)
    assert fetched.plan_id is None
    assert fetched.plan_snapshot.plan_id == plan_id


async def test_get_by_idempotency_key(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        created = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-2")
        )

    found = await transaction_repository.find_by_idempotency_key("key-2")
    assert found is not None
    assert found.id == created.id

    assert await transaction_repository.find_by_idempotency_key("nonexistent") is None


async def test_mark_paid_sets_external_payment_id_and_status(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        created = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-3")
        )
        await transaction_repository.mark_status(
            created.id, TransactionStatus.PAID, external_payment_id="yk-123"
        )

    fetched = await transaction_repository.get_by_id(created.id)
    assert fetched.status is TransactionStatus.PAID
    assert fetched.external_payment_id == "yk-123"


async def test_get_by_external_payment_id(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        created = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-4")
        )
        await transaction_repository.mark_status(
            created.id, TransactionStatus.PENDING, external_payment_id="yk-456"
        )

    found = await transaction_repository.find_by_external_payment_id("yk-456")
    assert found is not None
    assert found.id == created.id


async def test_list_paid_awaiting_reconciliation_only_returns_paid_orders(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-recon-paid")
        )
        await transaction_repository.mark_status(paid.id, TransactionStatus.PAID)
        await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-recon-pending")
        )

    awaiting = await transaction_repository.list_paid_awaiting_reconciliation(
        datetime_now(), since=datetime_now() - timedelta(days=1)
    )
    assert [order.id for order in awaiting] == [paid.id]


async def test_list_paid_awaiting_reconciliation_excludes_orders_paid_too_recently(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-recon-fresh")
        )
        await transaction_repository.mark_status(paid.id, TransactionStatus.PAID)

    # the cutoff precedes the order, so it's still inside the grace period
    cutoff = datetime_now() - timedelta(minutes=5)
    awaiting = await transaction_repository.list_paid_awaiting_reconciliation(
        cutoff, since=cutoff - timedelta(days=1)
    )
    assert paid.id not in [order.id for order in awaiting]


async def test_list_paid_awaiting_reconciliation_excludes_fulfilled_orders(
    transaction_repository: TransactionRepository,
    subscription_repository: SubscriptionRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-recon-fulfilled")
        )
        paid = await transaction_repository.mark_status(paid.id, TransactionStatus.PAID)
        subscription = await subscription_repository.create(
            CreateSubscriptionDto(
                user_id=user_id,
                remnawave_user_id=555101,
                status=SubscriptionStatus.ACTIVE,
                traffic_limit=100,
                device_limit=3,
                expire_at=datetime_now(),
                url="https://fake-panel.test/sub/555101",
                plan_snapshot=make_plan_snapshot(),
            )
        )
        await transaction_repository.mark_fulfilled(paid.id, subscription.id)

    fetched = await transaction_repository.get_by_id(paid.id)
    assert fetched.fulfilled_subscription_id == subscription.id
    # revenue is dated by paid_at, fulfilment must not move it
    assert fetched.paid_at == paid.paid_at

    awaiting = await transaction_repository.list_paid_awaiting_reconciliation(
        datetime_now(), since=datetime_now() - timedelta(days=1)
    )
    assert paid.id not in [order.id for order in awaiting]


async def test_mark_fulfilled_by_key_links_the_order_to_its_subscription(
    transaction_repository: TransactionRepository,
    subscription_repository: SubscriptionRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-fulfilled-now")
        )
        paid = await transaction_repository.mark_status(paid.id, TransactionStatus.PAID)
        subscription = await subscription_repository.create(
            CreateSubscriptionDto(
                user_id=user_id,
                remnawave_user_id=555102,
                status=SubscriptionStatus.ACTIVE,
                traffic_limit=100,
                device_limit=3,
                expire_at=datetime_now(),
                url="https://fake-panel.test/sub/555102",
                plan_snapshot=make_plan_snapshot(),
            )
        )
        await transaction_repository.mark_fulfilled_by_key("key-fulfilled-now", subscription.id)
        await transaction_repository.set_added_days("key-fulfilled-now", 31)
        # recorded once: a redelivered event can't change it
        await transaction_repository.set_added_days("key-fulfilled-now", 28)

    fetched = await transaction_repository.get_by_id(paid.id)
    assert fetched.fulfilled_subscription_id == subscription.id
    assert fetched.added_days == 31
    assert fetched.paid_at == paid.paid_at


async def test_list_paid_awaiting_reconciliation_excludes_orders_before_since(
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-recon-old")
        )
        await transaction_repository.mark_status(paid.id, TransactionStatus.PAID)
    await session.execute(
        update(Transaction)
        .where(Transaction.id == paid.id)
        .values(paid_at=datetime_now() - timedelta(days=10))
    )

    awaiting = await transaction_repository.list_paid_awaiting_reconciliation(
        datetime_now(), since=datetime_now() - timedelta(days=6)
    )
    assert paid.id not in [order.id for order in awaiting]


async def test_list_paginated_filters_by_status(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        pending = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-page-pending")
        )
        paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-page-paid")
        )
        await transaction_repository.mark_status(paid.id, TransactionStatus.PAID)

    orders, total = await transaction_repository.list_paginated(
        status=TransactionStatus.PAID, page=1, page_size=50
    )
    assert total == 1
    assert [order.id for order in orders] == [paid.id]

    orders, total = await transaction_repository.list_paginated(status=None, page=1, page_size=50)
    ids = {order.id for order in orders}
    assert pending.id in ids
    assert paid.id in ids
    assert total >= 2


async def test_list_paginated_and_summarize_filter_unfulfilled(
    transaction_repository: TransactionRepository,
    subscription_repository: SubscriptionRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        stuck = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-unfulfilled-stuck")
        )
        await transaction_repository.mark_status(stuck.id, TransactionStatus.PAID)
        issued = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-unfulfilled-issued")
        )
        await transaction_repository.mark_status(issued.id, TransactionStatus.PAID)
        await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-unfulfilled-pending")
        )
        subscription = await subscription_repository.create(
            CreateSubscriptionDto(
                user_id=user_id,
                remnawave_user_id=555103,
                status=SubscriptionStatus.ACTIVE,
                traffic_limit=100,
                device_limit=3,
                expire_at=datetime_now(),
                url="https://fake-panel.test/sub/555103",
                plan_snapshot=make_plan_snapshot(),
            )
        )
        await transaction_repository.mark_fulfilled(issued.id, subscription.id)

    orders, total = await transaction_repository.list_paginated(unfulfilled=True)
    assert [order.id for order in orders] == [stuck.id]
    assert total == 1

    rows = await transaction_repository.summarize(unfulfilled=True)
    assert [(status, count) for status, count, _, _ in rows] == [(TransactionStatus.PAID, 1)]


async def test_list_paginated_before_id_continues_past_new_orders(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        older = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-cursor-older")
        )
        newer = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-cursor-newer")
        )

    first, _ = await transaction_repository.list_paginated(user_id=user_id, page_size=1)
    assert [order.id for order in first] == [newer.id]

    # placed between "load more" clicks; offset paging would repeat `newer`
    async with uow:
        await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-cursor-newest")
        )

    rest, remaining = await transaction_repository.list_paginated(
        user_id=user_id, before_id=first[-1].id, page_size=5
    )
    assert [order.id for order in rest] == [older.id]
    assert remaining == 1


async def test_summarize_groups_by_status_and_honours_filters(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-sum-pending")
        )
        paid_ids = []
        for key in ("key-sum-paid-1", "key-sum-paid-2"):
            order = await transaction_repository.create(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key=key)
            )
            paid_ids.append(order.id)
    for order_id in paid_ids:
        await transaction_repository.mark_status(order_id, TransactionStatus.PAID)

    rows = await transaction_repository.summarize()
    assert (TransactionStatus.PAID, 2, Decimal("1000"), Decimal("1000")) in rows
    assert (TransactionStatus.PENDING, 1, Decimal("500"), Decimal("500")) in rows

    rows = await transaction_repository.summarize(status=TransactionStatus.PAID)
    assert rows == [(TransactionStatus.PAID, 2, Decimal("1000"), Decimal("1000"))]


async def test_summarize_by_subscription_takes_the_fulfilled_one_before_the_target(
    transaction_repository: TransactionRepository,
    subscription_repository: SubscriptionRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        subscriptions = [
            await subscription_repository.create(
                CreateSubscriptionDto(
                    user_id=user_id,
                    remnawave_user_id=remnawave_user_id,
                    status=SubscriptionStatus.ACTIVE,
                    traffic_limit=100,
                    device_limit=3,
                    expire_at=datetime_now(),
                    url=f"https://fake-panel.test/sub/{remnawave_user_id}",
                    plan_snapshot=make_plan_snapshot(),
                )
            )
            for remnawave_user_id in (555201, 555202)
        ]
        old, new = subscriptions
        changed = await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-sub-changed"),
                target_subscription_id=old.id,
            )
        )
        renewing = await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-sub-renewing"),
                target_subscription_id=new.id,
            )
        )
        await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-sub-other")
        )
    for order_id in (changed.id, renewing.id):
        await transaction_repository.mark_status(order_id, TransactionStatus.PAID)
    async with uow:
        await transaction_repository.mark_fulfilled(changed.id, new.id)

    old_rows = await transaction_repository.summarize(subscription_id=old.id)
    new_rows = await transaction_repository.summarize(subscription_id=new.id)

    assert old_rows == []
    assert new_rows == [(TransactionStatus.PAID, 2, Decimal("1000"), Decimal("1000"))]


async def test_list_paginated_filters_by_gateway_purchase_type_and_created_from(
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    session: AsyncSession,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        stars_renew = await transaction_repository.create(
            CreateTransactionDto(
                **{
                    **_order_dto(
                        user_id=user_id, plan_id=plan_id, idempotency_key="key-filter-stars"
                    ).__dict__,
                    "gateway_type": PaymentGatewayType.TELEGRAM_STARS,
                    "purchase_type": PurchaseType.RENEW,
                },
            )
        )
        old_yookassa = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-filter-old")
        )
    now = datetime_now()
    await session.execute(
        update(Transaction)
        .where(Transaction.id == old_yookassa.id)
        .values(created_at=now - timedelta(days=40))
    )

    by_gateway, _ = await transaction_repository.list_paginated(
        gateway_type=PaymentGatewayType.TELEGRAM_STARS
    )
    assert [order.id for order in by_gateway] == [stars_renew.id]

    by_type, _ = await transaction_repository.list_paginated(purchase_type=PurchaseType.RENEW)
    assert [order.id for order in by_type] == [stars_renew.id]

    recent, _ = await transaction_repository.list_paginated(created_from=now - timedelta(days=30))
    recent_ids = {order.id for order in recent}
    assert stars_renew.id in recent_ids
    assert old_yookassa.id not in recent_ids


async def test_list_gateway_types_returns_distinct_non_test_gateways(
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    session: AsyncSession,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        for key in ("gw-1", "gw-2"):
            await transaction_repository.create(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key=key)
            )
        test_order = await transaction_repository.create(
            CreateTransactionDto(
                **{
                    **_order_dto(
                        user_id=user_id, plan_id=plan_id, idempotency_key="gw-test"
                    ).__dict__,
                    "gateway_type": PaymentGatewayType.HELEKET,
                },
            )
        )
    await session.execute(
        update(Transaction).where(Transaction.id == test_order.id).values(is_test=True)
    )

    assert await transaction_repository.list_gateway_types() == [PaymentGatewayType.YOOKASSA]


async def test_list_paginated_search_matches_id_and_user_id(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        order = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-search")
        )

    by_id, _ = await transaction_repository.list_paginated(search=str(order.id))
    assert order.id in [item.id for item in by_id]

    none, total = await transaction_repository.list_paginated(search="no-such-order-zzz")
    assert (none, total) == ([], 0)

    huge, _ = await transaction_repository.list_paginated(search="9" * 30)
    assert huge == []


async def test_list_paginated_search_treats_wildcards_literally(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        exact = await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-wild-exact"),
                customer_email="a_b@example.com",
            )
        )
        await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-wild-other"),
                customer_email="aXb@example.com",
            )
        )

    orders, total = await transaction_repository.list_paginated(search="a_b@")
    assert [order.id for order in orders] == [exact.id]
    assert total == 1


async def test_cancel_expired_pending_only_touches_expired_pending_rows(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        expired_pending = await transaction_repository.create(
            CreateTransactionDto(
                **{
                    **_order_dto(
                        user_id=user_id, plan_id=plan_id, idempotency_key="key-bulk-expired"
                    ).__dict__,
                    "expires_at": datetime_now() - timedelta(minutes=1),
                },
            )
        )
        future_pending = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-bulk-future")
        )
        expired_paid = await transaction_repository.create(
            CreateTransactionDto(
                **{
                    **_order_dto(
                        user_id=user_id, plan_id=plan_id, idempotency_key="key-bulk-paid"
                    ).__dict__,
                    "expires_at": datetime_now() - timedelta(minutes=1),
                },
            )
        )
        await transaction_repository.mark_status(expired_paid.id, TransactionStatus.PAID)

        marked = await transaction_repository.cancel_expired_pending(
            datetime_now(), [expired_pending.id, expired_paid.id]
        )

    assert [order.id for order in marked] == [expired_pending.id]
    assert (await transaction_repository.get_by_id(expired_pending.id)).status == (
        TransactionStatus.CANCELED
    )
    assert (await transaction_repository.get_by_id(future_pending.id)).status == (
        TransactionStatus.PENDING
    )
    assert (await transaction_repository.get_by_id(expired_paid.id)).status == (
        TransactionStatus.PAID
    )


async def test_list_user_ids_with_paid_order(
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    payer = await user_repository.create(CreateUserDto(name="e", telegram_id=900_105))
    non_payer = await user_repository.create(CreateUserDto(name="f", telegram_id=900_106))

    async with uow:
        order = await transaction_repository.create(
            _order_dto(user_id=payer.id, plan_id=plan_id, idempotency_key="paid-e")
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    paid_ids = await transaction_repository.list_user_ids_with_paid_order([payer.id, non_payer.id])

    assert paid_ids == {payer.id}


async def test_user_id_queries_aggregate_across_many_users(
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    user_repository: UserRepository,
    plan_id: int,
) -> None:
    rub_buyers = [
        await user_repository.create(CreateUserDto(name=f"rub{i}", telegram_id=900_200 + i))
        for i in range(3)
    ]
    usd_buyers = [
        await user_repository.create(CreateUserDto(name=f"usd{i}", telegram_id=900_210 + i))
        for i in range(2)
    ]

    async with uow:
        for i, buyer in enumerate(rub_buyers):
            order = await transaction_repository.create(
                _order_dto(user_id=buyer.id, plan_id=plan_id, idempotency_key=f"chunk-rub-{i}")
            )
            await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
        for i, buyer in enumerate(usd_buyers):
            order = await transaction_repository.create(
                CreateTransactionDto(
                    **{
                        **_order_dto(
                            user_id=buyer.id, plan_id=plan_id, idempotency_key=f"chunk-usd-{i}"
                        ).__dict__,
                        "currency": Currency.USD,
                        "base_price": Decimal("100"),
                        "final_price": Decimal("100"),
                        "anchor_base_price": Decimal("100"),
                        "anchor_final_price": Decimal("100"),
                    },
                )
            )
            await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    all_ids = [b.id for b in rub_buyers + usd_buyers]

    anchor_total = await transaction_repository.sum_paid_anchor_amount_by_user_ids(all_ids)
    assert anchor_total == Decimal("1700")

    paid_ids = await transaction_repository.list_user_ids_with_paid_order(all_ids)
    assert paid_ids == set(all_ids)


async def test_count_paid_since_excludes_pending_and_old_orders(
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    session: AsyncSession,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        old_order = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="count-paid-old")
        )
    await transaction_repository.mark_status(old_order.id, TransactionStatus.PAID)
    # now() is frozen for the test transaction, so both rows get the same
    # paid_at; the old one is backdated by hand
    now = datetime_now()
    await session.execute(
        update(Transaction)
        .where(Transaction.id == old_order.id)
        .values(paid_at=now - timedelta(days=1))
    )
    since = now - timedelta(hours=1)
    async with uow:
        new_paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="count-paid-new")
        )
        pending = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="count-paid-pending")
        )
    await transaction_repository.mark_status(new_paid.id, TransactionStatus.PAID)

    count = await transaction_repository.count_paid_since(since)

    assert count == 1
    assert pending.status == TransactionStatus.PENDING


async def test_daily_paid_anchor_revenue_groups_by_day(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    since = datetime_now() - timedelta(days=1)
    async with uow:
        order = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="daily-rev")
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    daily = await transaction_repository.daily_paid_anchor_revenue(since)

    assert sum(paid.amount for paid in daily.values()) == Decimal("500")
    assert sum(paid.count for paid in daily.values()) == 1


async def test_list_user_ids_with_multiple_paid_orders_requires_more_than_one(
    transaction_repository: TransactionRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    single_payer = await user_repository.create(CreateUserDto(name="Single", telegram_id=900_101))

    async with uow:
        first = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="multi-1")
        )
        second = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="multi-2")
        )
        only = await transaction_repository.create(
            _order_dto(user_id=single_payer.id, plan_id=plan_id, idempotency_key="multi-3")
        )
    await transaction_repository.mark_status(first.id, TransactionStatus.PAID)
    await transaction_repository.mark_status(second.id, TransactionStatus.PAID)
    await transaction_repository.mark_status(only.id, TransactionStatus.PAID)

    result = await transaction_repository.list_user_ids_with_multiple_paid_orders(
        [user_id, single_payer.id]
    )

    assert result == {user_id}


async def test_lookups_are_scoped_to_the_gateway(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        created = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="key-scope")
        )
        await transaction_repository.mark_status(
            created.id, TransactionStatus.PENDING, external_payment_id="shared-id"
        )

    by_key = await transaction_repository.find_by_idempotency_key(
        "key-scope", gateway_type=created.gateway_type
    )
    assert by_key is not None and by_key.id == created.id
    assert (
        await transaction_repository.find_by_idempotency_key(
            "key-scope", gateway_type=PaymentGatewayType.YOOMONEY
        )
        is None
    )

    by_external = await transaction_repository.find_by_external_payment_id(
        "shared-id", gateway_type=created.gateway_type
    )
    assert by_external is not None and by_external.id == created.id
    assert (
        await transaction_repository.find_by_external_payment_id(
            "shared-id", gateway_type=PaymentGatewayType.YOOMONEY
        )
        is None
    )


async def test_sum_paid_promocode_discounts_leaves_out_the_plan_discount(
    transaction_repository: TransactionRepository,
    promocode_repository: PromocodeRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    promo = await promocode_repository.create(
        CreatePromocodeDto(code="TEN", reward_type=PromocodeRewardType.PERSONAL_DISCOUNT, reward=10)
    )
    async with uow:
        # 500 -20% plan -> 400, -10% promocode -> 360
        order = await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="promo-plan"),
                plan_snapshot=make_plan_snapshot(plan_id=plan_id, price_paid=Decimal("360")),
                plan_discount_percent=20,
                discount_percent=10,
                discount_source=DiscountSource.PERSONAL,
                discount_promocode_id=promo.id,
                final_price=Decimal("360"),
                anchor_final_price=Decimal("360"),
            )
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    count, amount = await transaction_repository.sum_paid_promocode_discounts()

    assert (count, amount) == (1, Decimal("40"))


@pytest.mark.parametrize(("paid_days_ago", "counted"), [(1, 1), (30, 0)])
async def test_count_open_new_orders_drops_paid_orders_past_reconcile(
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
    paid_days_ago: int,
    counted: int,
) -> None:
    async with uow:
        paid = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key=f"open-{paid_days_ago}")
        )
        await transaction_repository.mark_status(paid.id, TransactionStatus.PAID)
    await session.execute(
        update(Transaction)
        .where(Transaction.id == paid.id)
        .values(paid_at=datetime_now() - timedelta(days=paid_days_ago))
    )

    assert await transaction_repository.count_open_new_orders(user_id, datetime_now()) == counted


@pytest.mark.parametrize(
    ("gateway_type", "final_price", "is_test", "expected"),
    [
        (PaymentGatewayType.TELEGRAM_STARS, Decimal("100"), False, False),
        (PaymentGatewayType.YOOKASSA, Decimal("0"), False, False),
        (PaymentGatewayType.YOOKASSA, Decimal("100"), True, False),
        (PaymentGatewayType.YOOKASSA, Decimal("100"), False, True),
    ],
)
async def test_has_paid_order_outside_stars(
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
    gateway_type: PaymentGatewayType,
    final_price: Decimal,
    is_test: bool,
    expected: bool,
) -> None:
    dto = replace(
        _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="paid-purchase"),
        gateway_type=gateway_type,
        final_price=final_price,
        is_test=is_test,
    )
    async with uow:
        created = await transaction_repository.create(dto)
        await transaction_repository.mark_status(created.id, TransactionStatus.PAID)

    async with uow:
        assert await transaction_repository.has_paid_order_outside_stars(user_id) is expected


async def test_has_newer_order(
    transaction_repository: TransactionRepository, uow: UnitOfWork, user_id: int, plan_id: int
) -> None:
    async with uow:
        first = await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="newer-1"),
                channel=PurchaseChannel.BOT,
            )
        )
        await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="newer-2")
        )

    assert (
        await transaction_repository.has_newer_order(user_id, PurchaseChannel.BOT, first.id)
        is False
    )

    async with uow:
        await transaction_repository.create(
            replace(
                _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="newer-3"),
                channel=PurchaseChannel.BOT,
            )
        )

    assert (
        await transaction_repository.has_newer_order(user_id, PurchaseChannel.BOT, first.id) is True
    )


async def test_paid_at_is_set_once_and_survives_a_refund(
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    user_id: int,
    plan_id: int,
) -> None:
    async with uow:
        order = await transaction_repository.create(
            _order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="paid-at-once")
        )
    assert order.paid_at is None
    paid = await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
    assert paid.paid_at is not None
    paid_at = paid.paid_at - timedelta(days=3)
    await session.execute(
        update(Transaction).where(Transaction.id == order.id).values(paid_at=paid_at)
    )

    # a repeated PAID (a duplicate webhook) keeps the first moment, and so does a refund
    await transaction_repository.mark_status_if(
        order.id, TransactionStatus.PAID, current=frozenset({TransactionStatus.PAID})
    )
    await transaction_repository.mark_status_if(
        order.id, TransactionStatus.REFUNDED, current=frozenset({TransactionStatus.PAID})
    )

    session.expire_all()
    refunded = await transaction_repository.get_by_id(order.id)
    assert refunded.status is TransactionStatus.REFUNDED
    assert refunded.paid_at == paid_at


async def test_paid_sums_take_more_user_ids_than_asyncpg_takes_parameters(
    transaction_repository: TransactionRepository,
) -> None:
    # a referral downline is handed over whole; IN (...) caps out at 32767 binds
    sums = await transaction_repository.sum_paid_anchor_amount_per_user(list(range(1, 40_001)))

    assert sums == {}


async def test_count_paid_plan_discounts(
    transaction_repository: TransactionRepository,
    plan_repository: PlanRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    session: AsyncSession,
    user_id: int,
    plan_id: int,
) -> None:
    other_plan = await plan_repository.create(
        CreatePlanDto(
            public_code="discount-count-other",
            name="Discount Count Other",
            type=PlanType.BOTH,
            traffic_limit=100,
            device_limit=3,
        )
    )
    other_user = await user_repository.create(
        CreateUserDto(name="other-buyer", telegram_id=900_777)
    )
    now = datetime_now()
    since = now - timedelta(hours=1)

    async def order(
        key: str,
        *,
        status: TransactionStatus = TransactionStatus.PAID,
        plan: int = plan_id,
        user: int = user_id,
        plan_discount: int = 30,
        created_at: datetime = now,
        is_test: bool = False,
    ) -> None:
        async with uow:
            created = await transaction_repository.create(
                _order_dto(user_id=user, plan_id=plan, idempotency_key=key)
            )
        if status is not TransactionStatus.PENDING:
            await transaction_repository.mark_status(created.id, status)
        await session.execute(
            update(Transaction)
            .where(Transaction.id == created.id)
            .values(plan_discount_percent=plan_discount, created_at=created_at, is_test=is_test)
        )

    await order("dc-paid")
    await order("dc-pending", status=TransactionStatus.PENDING)
    await order("dc-refunded", status=TransactionStatus.REFUNDED)
    await order("dc-full-price", plan_discount=0)
    await order("dc-test", is_test=True)
    await order("dc-before-sale", created_at=since - timedelta(minutes=1))
    await order("dc-other-plan", plan=other_plan.id, created_at=since - timedelta(days=30))
    await order("dc-other-user", user=other_user.id)

    counts = await transaction_repository.count_paid_plan_discounts(
        user_id, {plan_id: since, other_plan.id: None}
    )

    assert counts == {plan_id: 1, other_plan.id: 1}
    assert await transaction_repository.count_paid_plan_discounts(user_id, {}) == {}
