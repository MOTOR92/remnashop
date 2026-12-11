import random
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
    PromocodeRewardType,
    PurchaseChannel,
    PurchaseType,
    TransactionStatus,
)
from app.core.utils.time import datetime_now
from app.modules.analytics.coverage import is_covered, paid_coverage
from app.modules.promocodes.dto import CreatePromocodeDto
from app.modules.promocodes.repository import PromocodeRepository
from app.modules.transactions.dto import CreateTransactionDto
from app.modules.transactions.repository import TransactionRepository
from app.modules.transactions.stats_repository import TransactionStatsRepository
from app.modules.users.dto import CreateUserDto
from app.modules.users.repository import UserRepository
from tests.modules.subscriptions.factories import make_plan_snapshot


def _order(user_id: int, plan_id: int, key: str) -> CreateTransactionDto:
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
        idempotency_key=key,
        expires_at=datetime_now() + timedelta(minutes=30),
    )


async def test_list_paid_returns_only_paid_non_test_rows_in_range(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
) -> None:
    user = await user_repository.create(CreateUserDto(name="u", telegram_id=861_001))
    async with uow:
        paid = await transaction_repository.create(
            replace(
                _order(user.id, plan_id, "stats-1"),
                anchor_base_price=Decimal("7"),
                anchor_final_price=Decimal("6"),
            )
        )
        await transaction_repository.create(_order(user.id, plan_id, "stats-2"))
        old = await transaction_repository.create(_order(user.id, plan_id, "stats-3"))
    for order in (paid, old):
        await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
    await session.execute(
        update(Transaction)
        .where(Transaction.id == old.id)
        .values(paid_at=datetime_now() - timedelta(days=40))
    )
    repo = TransactionStatsRepository(session)

    rows = await repo.list_paid(
        datetime_now() - timedelta(days=30), datetime_now() + timedelta(seconds=1)
    )

    assert [row.user_id for row in rows] == [user.id]
    assert rows[0].plan_name == "Basic"
    assert (rows[0].anchor_base_price, rows[0].anchor_final_price) == (Decimal("7"), Decimal("6"))
    assert rows[0].plan_discount_percent == 0
    assert len(await repo.list_paid(None, datetime_now() + timedelta(seconds=1))) == 2
    attempts = await repo.list_attempts(
        datetime_now() - timedelta(days=1), datetime_now() + timedelta(seconds=1)
    )
    assert sorted(a.status for a in attempts) == sorted(
        [TransactionStatus.PAID, TransactionStatus.PENDING, TransactionStatus.PAID]
    )


async def test_list_recent_paid_returns_newest_first(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
) -> None:
    user = await user_repository.create(CreateUserDto(name="u", telegram_id=861_002))
    async with uow:
        orders = [
            await transaction_repository.create(_order(user.id, plan_id, f"recent-{i}"))
            for i in range(4)
        ]
    for order in orders[:3]:
        await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
    for order, hours in zip(orders[:3], (3, 2, 1), strict=True):
        await session.execute(
            update(Transaction)
            .where(Transaction.id == order.id)
            .values(paid_at=datetime_now() + timedelta(days=1, hours=-hours))
        )

    rows = await TransactionStatsRepository(session).list_recent_paid(2)

    assert [row.paid_at for row in rows] == sorted((row.paid_at for row in rows), reverse=True)
    assert len(rows) == 2
    assert rows[0].paid_at > datetime_now() + timedelta(hours=22)
    assert rows[1].paid_at > datetime_now() + timedelta(hours=21)
    assert rows[0].paid_at > rows[1].paid_at


async def test_count_failed_by_gateway_and_stale_pending(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
) -> None:
    user = await user_repository.create(CreateUserDto(name="u", telegram_id=861_003))
    now = datetime_now()
    async with uow:
        failed = await transaction_repository.create(_order(user.id, plan_id, "cnt-1"))
        old_failed = await transaction_repository.create(_order(user.id, plan_id, "cnt-2"))
        stale = await transaction_repository.create(_order(user.id, plan_id, "cnt-3"))
        await transaction_repository.create(_order(user.id, plan_id, "cnt-4"))
    for order in (failed, old_failed):
        await transaction_repository.mark_status(order.id, TransactionStatus.FAILED)
    await session.execute(
        update(Transaction)
        .where(Transaction.id == old_failed.id)
        .values(updated_at=now - timedelta(hours=3))
    )
    await session.execute(
        update(Transaction)
        .where(Transaction.id == stale.id)
        .values(created_at=now - timedelta(hours=1))
    )
    repo = TransactionStatsRepository(session)

    failed_by_gateway = await repo.count_failed_by_gateway(now - timedelta(hours=1))
    stale_count = await repo.count_stale_pending(now - timedelta(minutes=30), now)

    assert failed_by_gateway[PaymentGatewayType.YOOKASSA] == 1
    assert stale_count == 1


async def _paid_history(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
    seed: int,
) -> dict[int, list[tuple[datetime, int]]]:
    rng = random.Random(seed)
    base = datetime_now() - timedelta(days=400)
    history: dict[int, list[tuple[datetime, int]]] = {}
    for u in range(6):
        user = await user_repository.create(
            CreateUserDto(name="cov", telegram_id=862_000 + seed * 10 + u)
        )
        payments: list[tuple[datetime, int]] = []
        for n in range(rng.randint(1, 6)):
            paid_at = base + timedelta(days=rng.randint(0, 380), hours=rng.randint(0, 23))
            # 0 is an unlimited order
            days = rng.choice((0, 7, 30, 30, 90, 365))
            # a calendar month records the days it really held; None is an older order
            added_days = rng.choice((None, 28, 31)) if days == 30 else None
            async with uow:
                order = await transaction_repository.create(
                    _order(user.id, plan_id, f"cov-{seed}-{u}-{n}")
                )
            await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
            await session.execute(
                update(Transaction)
                .where(Transaction.id == order.id)
                .values(paid_at=paid_at, duration_days=days, added_days=added_days)
            )
            payments.append((paid_at, added_days or days))
        history[user.id] = payments
    return history


@pytest.mark.parametrize("seed", [1, 2, 3])
async def test_sql_coverage_matches_the_python_reference(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
    seed: int,
) -> None:
    history = await _paid_history(
        user_repository, transaction_repository, session, uow, plan_id, seed
    )
    stats = TransactionStatsRepository(session)
    now = datetime_now()
    coverage = {user_id: paid_coverage(p) for user_id, p in history.items()}
    ours = set(history)
    points_at = [now + timedelta(days=offset) for offset in range(-400, 400, 13)]
    covered = await stats.users_covered_at(points_at, now)
    for point in points_at:
        expected = {u for u, segments in coverage.items() if is_covered(segments, point)}
        assert covered[point] & ours == expected, point

    rng = random.Random(seed)
    points = {u: now - timedelta(days=rng.randint(0, 400)) for u in history}
    expected_points = {u for u, at in points.items() if is_covered(coverage[u], at)}
    assert await stats.users_covered_at_their_points(points, now) == expected_points

    payers, _ = await stats.total_covered_days(now)
    assert payers >= len(history)


async def test_total_covered_days_matches_the_python_reference(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
) -> None:
    stats = TransactionStatsRepository(session)
    now = datetime_now()
    before_payers, before_days = await stats.total_covered_days(now)
    history = await _paid_history(
        user_repository, transaction_repository, session, uow, plan_id, seed=7
    )
    expected = sum(
        max((min(end, now) - start).total_seconds(), 0.0) / 86400
        for payments in history.values()
        for start, end in paid_coverage(payments)
    )
    payers, days = await stats.total_covered_days(now)
    assert payers - before_payers == len(history)
    assert days - before_days == pytest.approx(expected, abs=1e-3)


async def test_a_test_payment_with_zero_days_is_no_coverage(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
) -> None:
    user = await user_repository.create(CreateUserDto(name="tester", telegram_id=862_901))
    async with uow:
        order = await transaction_repository.create(_order(user.id, plan_id, "cov-test-payment"))
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
    await session.execute(
        update(Transaction).where(Transaction.id == order.id).values(duration_days=0, is_test=True)
    )
    now = datetime_now()
    later = now + timedelta(days=400)

    covered = await TransactionStatsRepository(session).users_covered_at([later], now)

    assert user.id not in covered[later]


async def test_coverage_of_many_unlimited_orders_stays_in_range(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    session: AsyncSession,
    uow: UnitOfWork,
    plan_id: int,
) -> None:
    # each free switch between unlimited plans is a paid order: they must not stack
    user = await user_repository.create(CreateUserDto(name="switcher", telegram_id=863_001))
    start = datetime_now() - timedelta(days=10)
    for n in range(80):
        async with uow:
            order = await transaction_repository.create(_order(user.id, plan_id, f"switch-{n}"))
        await transaction_repository.mark_status(order.id, TransactionStatus.PAID)
        await session.execute(
            update(Transaction)
            .where(Transaction.id == order.id)
            .values(paid_at=start + timedelta(minutes=n), duration_days=0)
        )
    now = datetime_now()

    covered = await TransactionStatsRepository(session).users_covered_at([now], now)

    assert user.id in covered[now]


@pytest.mark.parametrize(
    ("final", "price_paid", "raise_", "percent", "expected"),
    [
        # 300 -50%: method markup 10% -> final 165, plan price 150
        ("165", "150", "0", 50, "150"),
        # 300 -95%: raised to the gateway minimum 100, plan price 15
        ("100", "15", "85", 95, "285"),
        # no markup, no raise
        ("150", "150", "0", 50, "150"),
    ],
)
async def test_promocode_discount_is_counted_off_the_plans_price(
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    promocode_repository: PromocodeRepository,
    uow: UnitOfWork,
    session: AsyncSession,
    plan_id: int,
    final: str,
    price_paid: str,
    raise_: str,
    percent: int,
    expected: str,
) -> None:
    user = await user_repository.create(CreateUserDto(name="u", telegram_id=861_501))
    promo = await promocode_repository.create(
        CreatePromocodeDto(
            code="HALF", reward_type=PromocodeRewardType.PERSONAL_DISCOUNT, reward=percent
        )
    )
    async with uow:
        order = await transaction_repository.create(
            replace(
                _order(user.id, plan_id, "promo-markup"),
                plan_snapshot=make_plan_snapshot(plan_id=plan_id, price_paid=Decimal(price_paid)),
                base_price=Decimal("300"),
                anchor_base_price=Decimal("300"),
                discount_percent=percent,
                discount_source=DiscountSource.PERSONAL,
                discount_promocode_id=promo.id,
                final_price=Decimal(final),
                anchor_final_price=Decimal(final),
                min_amount_raise=Decimal(raise_),
            )
        )
    await transaction_repository.mark_status(order.id, TransactionStatus.PAID)

    count, amount = await transaction_repository.sum_paid_promocode_discounts()
    (paid,) = await TransactionStatsRepository(session).list_paid(None, datetime_now())

    assert (count, amount) == (1, Decimal(expected))
    assert paid.user_discount_amount == Decimal(expected)
