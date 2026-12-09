import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Final, Optional
from uuid import UUID, uuid4

import httpx
import pytest
from remnapy import RemnawaveSDK
from remnapy.enums import TrafficLimitStrategy
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, create_async_engine

from app.core.config import AppConfig
from app.core.constants import GB_TO_BYTES
from app.core.db.models.renewal_pin_resolution import RenewalPinResolution
from app.core.db.models.subscription import Subscription
from app.core.db.models.subscription_purchase_idempotency import SubscriptionPurchaseIdempotency
from app.core.db.models.traffic_cycle_reset import TrafficCycleReset
from app.core.db.models.traffic_cycle_resolution import TrafficCycleResolution
from app.core.db.models.transaction import Transaction
from app.core.db.models.user import User
from app.core.db.panel_profile_locks import PROFILE_LOCK_ENGINE_KEY, PanelProfileBusyError
from app.core.db.uow import UnitOfWork
from app.core.enums import (
    Currency,
    DiscountSource,
    PaymentGatewayType,
    PurchaseChannel,
    PurchaseType,
    SubscriptionStatus,
    TransactionStatus,
)
from app.core.exceptions import RetryableTaskError, ValidationError
from app.core.utils.time import datetime_now
from app.modules.pricing import PricingRepository
from app.modules.settings import SettingsRepository
from app.modules.subscriptions.credit_segment_repository import CreditSegmentRepository
from app.modules.subscriptions.domain import OrderNotPaidError, SupersededError
from app.modules.subscriptions.dto import (
    CreateSubscriptionDto,
    PurchaseRollbackDto,
    PurchaseSubscriptionDto,
    SubscriptionDto,
)
from app.modules.subscriptions.idempotency_repository import PurchaseIdempotencyRepository
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.panel import new_panel_user
from app.modules.subscriptions.panel_sync import from_panel
from app.modules.subscriptions.profile_guard import guard_in_transaction, profile_guard
from app.modules.subscriptions.renewal_recovery_dto import (
    RenewalRecoveryCommand,
    RenewalRecoveryResult,
)
from app.modules.subscriptions.renewal_recovery_repository import RenewalRecoveryRepository
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.revoker import PanelSubscriptionRevoker
from app.modules.subscriptions.rollback import PurchaseRollbackService
from app.modules.subscriptions.traffic_cycle_operations import (
    ReviewTrafficCycleDto,
    TrafficCycleReview,
)
from app.modules.subscriptions.traffic_cycle_repository import TrafficCycleRepository
from app.modules.subscriptions.traffic_grid import next_point, on_grid, period_for, reset_proof
from app.modules.subscriptions.usecases.purchase_subscription import PurchaseSubscriptionUseCase
from app.modules.subscriptions.usecases.recover_terminal_renewal import (
    ListTerminalRenewalsUseCase,
    RecoverTerminalRenewalUseCase,
)
from app.modules.subscriptions.usecases.reset_paid_traffic_cycle import ResetPaidTrafficCycleUseCase
from app.modules.subscriptions.usecases.resolve_traffic_cycle import (
    ListTrafficCycleReviewsUseCase,
    ResolveTrafficCycleResetUseCase,
)
from app.modules.subscriptions.usecases.sweep_traffic_cycles import SweepTrafficCyclesUseCase
from app.modules.subscriptions.usecases.sync_subscription_status import (
    SyncSubscriptionStatusUseCase,
)
from app.modules.transactions import TransactionRepository
from app.modules.transactions.dto import CreateTransactionDto
from app.modules.users import CreateUserDto, UserDto, UserRepository
from tests.fakes.events import RecordingEventPublisher
from tests.fakes.recurring import make_recurring_lifecycle
from tests.fakes.remnawave import make_fake_remnawave_transport
from tests.modules.subscriptions.factories import make_eligibility, make_plan_snapshot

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


@pytest.fixture
async def quota_engine() -> AsyncIterator[AsyncEngine]:
    engine = create_async_engine(AppConfig.get().database.dsn)
    try:
        yield engine
    finally:
        await engine.dispose()


@asynccontextmanager
async def _profile(
    engine: AsyncEngine,
    sdk: RemnawaveSDK,
    *,
    due_offset: timedelta = timedelta(minutes=-1),
    expiry_offset: timedelta = timedelta(days=30),
    status: SubscriptionStatus = SubscriptionStatus.ACTIVE,
) -> AsyncIterator[SubscriptionDto]:
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        users = UserRepository(session)
        user = await users.create(CreateUserDto(name="quota-test-buyer", telegram_id=9201001))
        now = datetime_now()
        due = now + due_offset
        expire_at = now + expiry_offset
        plan = make_plan_snapshot(
            price_paid=Decimal("100"),
            traffic_limit_strategy=TrafficLimitStrategy.MONTH_ROLLING,
        )
        panel = await sdk.users.create_user(
            new_panel_user(user, plan, expire_at, "quota_test_").model_copy(
                update={"traffic_limit_strategy": TrafficLimitStrategy.NO_RESET}
            )
        )
        subscription = await SubscriptionRepository(session).create(
            CreateSubscriptionDto(
                user_id=user.id,
                remnawave_user_id=panel.id,
                status=status,
                traffic_limit=100,
                device_limit=3,
                traffic_limit_strategy=TrafficLimitStrategy.MONTH_ROLLING,
                expire_at=panel.expire_at,
                url=panel.subscription_url,
                plan_snapshot=plan,
                traffic_cycle_anchor_at=due - timedelta(days=30),
                traffic_cycle_period_days=30,
                traffic_cycle_next_at=due,
            )
        )
        await session.commit()
    try:
        yield subscription
    finally:
        async with AsyncSession(engine) as session:
            await session.execute(delete(User).where(User.id == subscription.user_id))
            await session.commit()


def _case(session: AsyncSession, sdk: RemnawaveSDK) -> ResetPaidTrafficCycleUseCase:
    subscriptions = SubscriptionRepository(session)
    return ResetPaidTrafficCycleUseCase(
        subscriptions,
        TrafficCycleRepository(session),
        UserRepository(session),
        sdk,
        UnitOfWork(session),
        SubscriptionLifecycleService(subscriptions, CreditSegmentRepository(session)),
    )


class _Panel:
    def __init__(self, *, lose_response: bool = False) -> None:
        transport, self.store, _ = make_fake_remnawave_transport()
        self.resets = 0
        self.writes = 0
        self.lose_renew_response = False

        def handler(request: httpx.Request) -> httpx.Response:
            if request.method != "GET":
                self.writes += 1
            response = transport.handle_request(request)
            if (
                self.lose_renew_response
                and request.method == "PATCH"
                and request.url.path.endswith("/users")
                and b'"expireAt"' in request.content
            ):
                self.lose_renew_response = False
                raise httpx.ReadTimeout("renewal applied, response lost", request=request)
            if request.url.path.endswith("/actions/reset-traffic"):
                self.resets += 1
                if lose_response and self.resets == 1:
                    raise httpx.ReadTimeout("reset applied, response lost", request=request)
            return response

        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), base_url="http://fake-panel.test/api"
        )
        self.sdk = RemnawaveSDK(client=self.client)

    async def close(self) -> None:
        await self.client.aclose()


async def _run(engine: AsyncEngine, panel: _Panel, subscription_id: int) -> str:
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        return await _case(session, panel.sdk).system(subscription_id)


async def test_due_cycle_resets_once_even_after_lost_reply(quota_engine: AsyncEngine) -> None:
    panel = _Panel(lose_response=True)
    try:
        async with _profile(
            quota_engine, panel.sdk, status=SubscriptionStatus.LIMITED
        ) as subscription:
            payload = panel.store[subscription.remnawave_user_id]
            payload["userTraffic"]["usedTrafficBytes"] = 100 * GB_TO_BYTES
            payload["status"] = "LIMITED"
            with pytest.raises(Exception, match="reset applied, response lost"):
                await _run(quota_engine, panel, subscription.id)
            assert panel.resets == 1
            async with AsyncSession(quota_engine) as session:
                attempt = await session.scalar(
                    select(TrafficCycleReset).where(
                        TrafficCycleReset.subscription_id == subscription.id
                    )
                )
                assert attempt is not None
                assert attempt.state == "attempted"
            # The customer already consumed part of the renewed quota before recovery.
            payload["userTraffic"]["usedTrafficBytes"] = 5 * GB_TO_BYTES
            assert await _run(quota_engine, panel, subscription.id) == "applied"
            assert await _run(quota_engine, panel, subscription.id) == "not_due"
            assert panel.resets == 1
            assert payload["userTraffic"]["usedTrafficBytes"] == 5 * GB_TO_BYTES
            async with AsyncSession(quota_engine) as session:
                row = await SubscriptionRepository(session).get_by_id(subscription.id)
                assert row.status is SubscriptionStatus.ACTIVE
                assert row.traffic_cycle_anchor_at == subscription.traffic_cycle_anchor_at
                assert subscription.traffic_cycle_next_at is not None
                assert row.traffic_cycle_next_at == (
                    subscription.traffic_cycle_next_at + timedelta(days=30)
                )
                assert not await SubscriptionRepository(session).has_open_cycle_reset(
                    subscription.remnawave_user_id
                )
    finally:
        await panel.close()


async def test_committed_claim_without_proof_is_never_sent_again(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _profile(quota_engine, panel.sdk) as subscription:
            assert subscription.traffic_cycle_next_at is not None
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                repo = TrafficCycleRepository(session)
                claim = await repo.claim(
                    subscription_id=subscription.id,
                    panel_id=subscription.remnawave_user_id,
                    owner_id=subscription.user_id,
                    due=subscription.traffic_cycle_next_at,
                    now=datetime_now(),
                    previous_reset=None,
                )
                await session.commit()
            assert await _run(quota_engine, panel, subscription.id) == "waiting"
            async with AsyncSession(quota_engine) as session:
                await session.execute(
                    update(TrafficCycleReset)
                    .where(TrafficCycleReset.id == claim)
                    .values(attempted_at=datetime_now() - timedelta(minutes=3))
                )
                await session.commit()
            assert await _run(quota_engine, panel, subscription.id) == "waiting"
            assert await _run(quota_engine, panel, subscription.id) == "review"
            assert panel.resets == 0
    finally:
        await panel.close()


async def test_future_cycle_and_panel_drift_are_not_reset(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _profile(quota_engine, panel.sdk, due_offset=timedelta(days=1)) as subscription:
            assert await _run(quota_engine, panel, subscription.id) == "not_due"
        # The fake panel uses unique IDs within each transport; the old DB row was removed.
        async with _profile(quota_engine, panel.sdk) as subscription:
            panel.store[subscription.remnawave_user_id]["trafficLimitBytes"] = 1
            assert await _run(quota_engine, panel, subscription.id) == "panel_drift"
        assert panel.resets == 0
    finally:
        await panel.close()


async def test_journal_rejects_second_open_claim_for_same_profile(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _profile(quota_engine, panel.sdk) as subscription:
            assert subscription.traffic_cycle_next_at is not None
            async with AsyncSession(quota_engine) as session:
                repo = TrafficCycleRepository(session)
                await repo.claim(
                    subscription_id=subscription.id,
                    panel_id=subscription.remnawave_user_id,
                    owner_id=subscription.user_id,
                    due=subscription.traffic_cycle_next_at,
                    now=datetime_now(),
                    previous_reset=None,
                )
                await session.commit()
            async with AsyncSession(quota_engine) as session:
                repo = TrafficCycleRepository(session)
                with pytest.raises(IntegrityError):
                    await repo.claim(
                        subscription_id=subscription.id,
                        panel_id=subscription.remnawave_user_id,
                        owner_id=subscription.user_id,
                        due=subscription.traffic_cycle_next_at - timedelta(days=30),
                        now=datetime_now(),
                        previous_reset=None,
                    )
                await session.rollback()
    finally:
        await panel.close()


async def test_profile_guard_is_cross_session_and_profile_local(
    quota_engine: AsyncEngine,
) -> None:
    async with AsyncSession(quota_engine) as first, AsyncSession(quota_engine) as second:

        async def contend() -> None:
            async with profile_guard(second, 9201002):
                raise AssertionError("concurrent lock acquired")

        async with profile_guard(first, 9201002):
            async with profile_guard(first, 9201002):
                pass
            with pytest.raises(RetryableTaskError):
                await asyncio.create_task(contend())
            async with profile_guard(second, 9201003):
                pass
        async with profile_guard(second, 9201002):
            pass


@asynccontextmanager
async def _buyer(engine: AsyncEngine) -> AsyncIterator[UserDto]:
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        buyer = await UserRepository(session).create(
            CreateUserDto(name="quota-purchase-test", telegram_id=9201004)
        )
        await session.commit()
    try:
        yield buyer
    finally:
        async with AsyncSession(engine) as session:
            await session.execute(
                delete(RenewalPinResolution).where(RenewalPinResolution.owner_id == buyer.id)
            )
            await session.execute(
                delete(SubscriptionPurchaseIdempotency).where(
                    SubscriptionPurchaseIdempotency.key.startswith(f"quota-test-{buyer.id}-")
                )
            )
            await session.execute(
                delete(SubscriptionPurchaseIdempotency).where(
                    SubscriptionPurchaseIdempotency.key.in_(
                        select(Transaction.idempotency_key).where(Transaction.user_id == buyer.id)
                    )
                )
            )
            await session.execute(delete(User).where(User.id == buyer.id))
            await session.commit()


def _purchase_case(session: AsyncSession, panel: _Panel) -> PurchaseSubscriptionUseCase:
    subscriptions = SubscriptionRepository(session)
    return PurchaseSubscriptionUseCase(
        subscriptions,
        make_eligibility(session),
        panel.sdk,
        UnitOfWork(session),
        RecordingEventPublisher(),
        SubscriptionLifecycleService(subscriptions, CreditSegmentRepository(session)),
        PricingRepository(session),
        PurchaseIdempotencyRepository(session),
        UserRepository(session),
        AppConfig.get(),
        SettingsRepository(session),
        recurring_closer=make_recurring_lifecycle(session),
    )


def _purchase(
    buyer: UserDto,
    kind: PurchaseType = PurchaseType.NEW,
    *,
    target: Optional[int] = None,
    trial: bool = False,
) -> PurchaseSubscriptionDto:
    price = Decimal(0) if trial else Decimal(299)
    return PurchaseSubscriptionDto(
        user_id=buyer.id,
        plan_snapshot=make_plan_snapshot(
            plan_id=2 if trial else 1,
            price_paid=price,
            is_trial=trial,
            traffic_limit_strategy=TrafficLimitStrategy.MONTH_ROLLING,
            traffic_reset_by_core=not trial,
        ),
        duration_days=3 if trial else 30,
        price_paid=price,
        currency=Currency.RUB,
        purchase_type=kind,
        target_subscription_id=target,
        idempotency_key=f"quota-test-{buyer.id}-{uuid4().hex}",
        reset_traffic=not trial,
        apply_current_plan=True,
        enforce_subscription_cap=False,
    )


async def _buy(
    engine: AsyncEngine,
    panel: _Panel,
    buyer: UserDto,
    data: PurchaseSubscriptionDto,
    *,
    enabled: bool,
) -> SubscriptionDto:
    # This fixture parameter selects the sold strategy, not an environment flag.
    if data.purchase_type is PurchaseType.NEW:
        data = replace(
            data,
            plan_snapshot=replace(
                data.plan_snapshot,
                traffic_reset_by_core=enabled and not data.plan_snapshot.is_trial,
            ),
        )
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        return await _purchase_case(session, panel)(buyer, data)


async def test_early_renew_keeps_remaining_quota_and_original_cycle(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            assert original.managed_traffic_cycle
            assert original.traffic_cycle_anchor_at is not None
            assert original.traffic_cycle_next_at == (
                original.traffic_cycle_anchor_at + timedelta(days=30)
            )
            assert original.traffic_limit_strategy is TrafficLimitStrategy.MONTH_ROLLING
            payload = panel.store[original.remnawave_user_id]
            assert payload["trafficLimitStrategy"] == "NO_RESET"
            payload["userTraffic"]["usedTrafficBytes"] = 80 * GB_TO_BYTES
            order = _purchase(buyer, PurchaseType.RENEW, target=original.id)
            # Renewal follows the sold Core strategy, not an environment flag.
            renewed = await _buy(quota_engine, panel, buyer, order, enabled=False)
            repeated = await _buy(quota_engine, panel, buyer, order, enabled=False)
            assert renewed.id == repeated.id == original.id
            assert renewed.expire_at == repeated.expire_at
            assert abs(renewed.expire_at - original.expire_at - timedelta(days=30)) < timedelta(
                milliseconds=2
            )
            assert renewed.traffic_cycle_next_at == original.traffic_cycle_next_at
            assert renewed.traffic_cycle_anchor_at == original.traffic_cycle_anchor_at
            assert payload["userTraffic"]["usedTrafficBytes"] == 80 * GB_TO_BYTES
            assert payload["trafficLimitBytes"] == 100 * GB_TO_BYTES
            assert panel.resets == 0
            assert await _run(quota_engine, panel, original.id) == "not_due"

            # Move the fixed test grid to a due boundary, without touching the
            # paid expiry or panel usage.
            due = datetime_now() - timedelta(seconds=1)
            async with AsyncSession(quota_engine) as session:
                await session.execute(
                    update(Subscription)
                    .where(Subscription.id == original.id)
                    .values(
                        traffic_cycle_anchor_at=due - timedelta(days=30),
                        traffic_cycle_next_at=due,
                    )
                )
                await session.commit()
            async with AsyncSession(
                quota_engine, expire_on_commit=False, autoflush=False
            ) as session:
                sweep = SweepTrafficCyclesUseCase(
                    TrafficCycleRepository(session), _case(session, panel.sdk), UnitOfWork(session)
                )
                await sweep.system()
                await sweep.system()
            assert panel.resets == 1
            assert payload["userTraffic"]["usedTrafficBytes"] == 0
            async with AsyncSession(quota_engine) as session:
                row = await SubscriptionRepository(session).get_by_id(original.id)
                assert row.traffic_cycle_next_at == due + timedelta(days=30)
                assert row.expire_at == renewed.expire_at
    finally:
        await panel.close()


@pytest.mark.parametrize("strategy", list(TrafficLimitStrategy))
async def test_native_strategy_stays_panel_owned(
    quota_engine: AsyncEngine, strategy: TrafficLimitStrategy
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            data = _purchase(buyer)
            data = replace(
                data, plan_snapshot=replace(data.plan_snapshot, traffic_limit_strategy=strategy)
            )
            native = await _buy(quota_engine, panel, buyer, data, enabled=False)
            assert not native.managed_traffic_cycle
            assert panel.store[native.remnawave_user_id]["trafficLimitStrategy"] == strategy.value
    finally:
        await panel.close()


async def test_explicit_core_grant_keeps_reset_strategy(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            data = _purchase(buyer)
            data = replace(
                data,
                price_paid=Decimal(0),
                plan_snapshot=replace(data.plan_snapshot, price_paid=Decimal(0)),
            )
            granted = await _buy(quota_engine, panel, buyer, data, enabled=True)
            assert granted.managed_traffic_cycle
            assert granted.plan_snapshot.traffic_reset_by_core
            assert panel.store[granted.remnawave_user_id]["trafficLimitStrategy"] == "NO_RESET"
            due = datetime_now() - timedelta(seconds=1)
            async with AsyncSession(quota_engine) as session:
                await session.execute(
                    update(Subscription)
                    .where(Subscription.id == granted.id)
                    .values(
                        traffic_cycle_anchor_at=due - timedelta(days=30),
                        traffic_cycle_next_at=due,
                    )
                )
                await session.commit()
            assert await _run(quota_engine, panel, granted.id) == "applied"
            assert panel.resets == 1
    finally:
        await panel.close()


async def test_native_profile_cannot_change_reset_owner_via_renewal(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            native = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=False)
            writes = panel.writes
            with pytest.raises(ValidationError, match="reset ownership"):
                await _buy(
                    quota_engine,
                    panel,
                    buyer,
                    _purchase(buyer, PurchaseType.RENEW, target=native.id),
                    enabled=True,
                )
            assert panel.writes == writes
    finally:
        await panel.close()


async def test_native_monthly_preserves_native_renewal(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=False)
            assert not original.managed_traffic_cycle
            payload = panel.store[original.remnawave_user_id]
            assert payload["trafficLimitStrategy"] == "MONTH_ROLLING"
            payload["userTraffic"]["usedTrafficBytes"] = 80 * GB_TO_BYTES
            renewed = await _buy(
                quota_engine,
                panel,
                buyer,
                replace(
                    _purchase(buyer, PurchaseType.RENEW, target=original.id),
                    plan_snapshot=original.plan_snapshot,
                ),
                enabled=False,
            )
            assert not renewed.managed_traffic_cycle
            assert panel.resets == 1
            assert payload["userTraffic"]["usedTrafficBytes"] == 0
    finally:
        await panel.close()


async def test_trial_conversion_uses_durable_initial_reset(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            trial = await _buy(
                quota_engine, panel, buyer, _purchase(buyer, trial=True), enabled=True
            )
            assert not trial.managed_traffic_cycle
            payload = panel.store[trial.remnawave_user_id]
            payload["userTraffic"]["usedTrafficBytes"] = 9 * GB_TO_BYTES
            order = _purchase(buyer)
            purchased = await _buy(quota_engine, panel, buyer, order, enabled=True)
            assert purchased.id != trial.id
            assert purchased.remnawave_user_id == trial.remnawave_user_id
            assert purchased.url == trial.url
            assert purchased.traffic_cycle_next_at == purchased.traffic_cycle_anchor_at
            assert purchased.managed_traffic_cycle
            assert panel.resets == 0
            assert await _run(quota_engine, panel, purchased.id) == "applied"
            assert payload["userTraffic"]["usedTrafficBytes"] == 0
            payload["userTraffic"]["usedTrafficBytes"] = 3 * GB_TO_BYTES
            retry = await _buy(quota_engine, panel, buyer, order, enabled=True)
            assert retry.id == purchased.id
            assert await _run(quota_engine, panel, purchased.id) == "not_due"
            assert panel.resets == 1
            assert payload["userTraffic"]["usedTrafficBytes"] == 3 * GB_TO_BYTES
    finally:
        await panel.close()


async def test_lapsed_renewal_starts_a_new_cycle(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            payload = panel.store[original.remnawave_user_id]
            past = datetime_now() - timedelta(days=1)
            payload["expireAt"] = past.isoformat()
            payload["status"] = "EXPIRED"
            payload["userTraffic"]["usedTrafficBytes"] = 100 * GB_TO_BYTES
            async with AsyncSession(quota_engine) as session:
                await session.execute(
                    update(Subscription)
                    .where(Subscription.id == original.id)
                    .values(expire_at=past, status=SubscriptionStatus.EXPIRED)
                )
                await session.commit()
            renewed = await _buy(
                quota_engine,
                panel,
                buyer,
                _purchase(buyer, PurchaseType.RENEW, target=original.id),
                enabled=True,
            )
            assert renewed.traffic_cycle_anchor_at is not None
            assert renewed.traffic_cycle_next_at == renewed.traffic_cycle_anchor_at
            assert renewed.expire_at > datetime_now()
            assert panel.resets == 0
            assert await _run(quota_engine, panel, renewed.id) == "applied"
            assert panel.resets == 1
            assert payload["userTraffic"]["usedTrafficBytes"] == 0
    finally:
        await panel.close()


async def test_stale_panel_quota_is_not_adopted(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            payload = panel.store[original.remnawave_user_id]
            payload["trafficLimitBytes"] = 300 * 1024**2
            payload["trafficLimitStrategy"] = "MONTH"
            payload["expireAt"] = (original.expire_at + timedelta(days=3)).isoformat()
            actual = await panel.sdk.users.get_user_by_id(original.remnawave_user_id)
            async with AsyncSession(
                quota_engine, expire_on_commit=False, autoflush=False
            ) as session:
                repo = SubscriptionRepository(session)
                sync = SyncSubscriptionStatusUseCase(
                    repo,
                    UnitOfWork(session),
                    RecordingEventPublisher(),
                    SubscriptionLifecycleService(repo, CreditSegmentRepository(session)),
                    panel.sdk,
                    SettingsRepository(session),
                )
                row = await sync.system(
                    from_panel(actual, original.remnawave_user_id, "admin_pull")
                )
                assert row is not None
                assert row.expire_at == original.expire_at
                assert row.traffic_limit == 100
                assert row.traffic_limit_strategy is TrafficLimitStrategy.MONTH_ROLLING
    finally:
        await panel.close()


async def test_early_renew_cannot_change_existing_quota(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            order = _purchase(buyer, PurchaseType.RENEW, target=original.id)
            order = replace(order, plan_snapshot=replace(order.plan_snapshot, traffic_limit=200))
            with pytest.raises(ValidationError, match="current period"):
                await _buy(quota_engine, panel, buyer, order, enabled=True)
            assert panel.store[original.remnawave_user_id]["trafficLimitBytes"] == 100 * GB_TO_BYTES
            assert panel.resets == 0
    finally:
        await panel.close()


def _resolver(session: AsyncSession, panel: _Panel) -> ResolveTrafficCycleResetUseCase:
    return ResolveTrafficCycleResetUseCase(
        SubscriptionRepository(session),
        TrafficCycleRepository(session),
        panel.sdk,
        _case(session, panel.sdk),
        UnitOfWork(session),
    )


async def _review_attempt(
    engine: AsyncEngine,
    subscription: SubscriptionDto,
    *,
    reason: str = "outcome_unconfirmed",
    marker: Optional[datetime] = None,
) -> TrafficCycleReview:
    assert subscription.traffic_cycle_next_at is not None
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        repo = TrafficCycleRepository(session)
        attempt_id = await repo.claim(
            subscription_id=subscription.id,
            owner_id=subscription.user_id,
            panel_id=subscription.remnawave_user_id,
            due=subscription.traffic_cycle_next_at,
            now=datetime_now() - timedelta(minutes=3),
            previous_reset=marker,
        )
        attempt = await repo.open_reset(subscription.remnawave_user_id)
        assert attempt is not None and attempt.id == attempt_id
        await repo.review(attempt, reason)
        result = repo.review_snapshot(attempt)
        await session.commit()
        return result


async def _review_rows(engine: AsyncEngine) -> list[TrafficCycleReview]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return await ListTrafficCycleReviewsUseCase(
            TrafficCycleRepository(session), UnitOfWork(session)
        ).system(100)


async def _audit(engine: AsyncEngine, attempt_id: UUID) -> list[TrafficCycleResolution]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return list(
            await session.scalars(
                select(TrafficCycleResolution)
                .where(TrafficCycleResolution.reset_id == attempt_id)
                .order_by(TrafficCycleResolution.resolved_at)
            )
        )


async def test_review_accept_late_proof_never_resets_existing_usage(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _profile(
            quota_engine,
            panel.sdk,
            due_offset=timedelta(minutes=-5),
            status=SubscriptionStatus.LIMITED,
        ) as subscription:
            review = await _review_attempt(quota_engine, subscription)
            marker = review.attempted_at + timedelta(seconds=1)
            payload = panel.store[subscription.remnawave_user_id]
            payload["lastTrafficResetAt"] = marker.isoformat()
            payload["status"] = "ACTIVE"
            payload["userTraffic"]["usedTrafficBytes"] = 5 * GB_TO_BYTES
            assert review in await _review_rows(quota_engine)
            data = ReviewTrafficCycleDto(
                attempt_id=review.attempt_id,
                action="accept",
                expected_attempted_at=review.attempted_at,
                expected_reset_at=marker,
                reason="Verified delayed reset marker",
            )
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                resolver = _resolver(session, panel)
                inspected = await resolver.system(
                    ReviewTrafficCycleDto(attempt_id=review.attempt_id)
                )
                assert inspected.observed_reset_at == marker
                assert inspected.used_traffic_bytes == 5 * GB_TO_BYTES
                assert inspected.projection_matches and not inspected.retry_eligible
                with pytest.raises(ValueError, match="evidence or paid projection"):
                    await resolver.system(replace(data, expected_reset_at=None))
                assert await _audit(quota_engine, review.attempt_id) == []
                result = await resolver.system(data)
                assert result.outcome == "applied"
                assert result.attempt.state == "applied"
                with pytest.raises(ValueError, match="no longer in review"):
                    await resolver.system(data)
            assert panel.resets == 0
            assert payload["userTraffic"]["usedTrafficBytes"] == 5 * GB_TO_BYTES
            audit = await _audit(quota_engine, review.attempt_id)
            assert len(audit) == 1
            assert audit[0].action == "accept"
            assert audit[0].previous_attempted_at == review.attempted_at
            assert audit[0].observed_reset_at == marker
            assert audit[0].previous_failure_code == "outcome_unconfirmed"
            assert await _review_rows(quota_engine) == []
            async with AsyncSession(quota_engine) as session:
                stored = await SubscriptionRepository(session).get_by_id(subscription.id)
                assert stored.status is SubscriptionStatus.ACTIVE
                assert stored.traffic_cycle_last_reset_at == marker
                assert stored.traffic_cycle_next_at == review.due_at + timedelta(days=30)
    finally:
        await panel.close()


async def test_operator_retry_is_fenced_and_recovered_after_lost_reply(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel(lose_response=True)
    try:
        async with _profile(
            quota_engine, panel.sdk, due_offset=timedelta(minutes=-5)
        ) as subscription:
            review = await _review_attempt(quota_engine, subscription)
            payload = panel.store[subscription.remnawave_user_id]
            payload["userTraffic"]["usedTrafficBytes"] = 80 * GB_TO_BYTES
            command = ReviewTrafficCycleDto(
                attempt_id=review.attempt_id,
                action="retry",
                expected_attempted_at=review.attempted_at,
                expected_reset_at=None,
                reason="Verified panel logs: reset never executed",
                no_inflight=True,
                verified_not_applied=True,
            )
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                resolver = _resolver(session, panel)
                inspected = await resolver.system(
                    ReviewTrafficCycleDto(attempt_id=review.attempt_id)
                )
                assert inspected.retry_eligible
                with pytest.raises(ValueError, match="cannot still execute"):
                    await resolver.system(replace(command, no_inflight=False))
                with pytest.raises(ValueError, match="Independent evidence"):
                    await resolver.system(replace(command, verified_not_applied=False))
                with pytest.raises(ValueError, match="attempt changed"):
                    await resolver.system(replace(command, expected_attempted_at=datetime_now()))
                marker = review.attempted_at + timedelta(seconds=1)
                payload["lastTrafficResetAt"] = marker.isoformat()
                with pytest.raises(ValueError, match="evidence or paid projection"):
                    await resolver.system(command)
                with pytest.raises(ValueError, match="Retry is unsafe"):
                    await resolver.system(replace(command, expected_reset_at=marker))
                payload["lastTrafficResetAt"] = None
                assert panel.resets == 0
                assert await _audit(quota_engine, review.attempt_id) == []
                with pytest.raises(Exception, match="reset applied, response lost"):
                    await resolver.system(command)
            assert panel.resets == 1
            audit = await _audit(quota_engine, review.attempt_id)
            assert len(audit) == 1 and audit[0].action == "retry"
            assert audit[0].previous_attempted_at == review.attempted_at
            payload["userTraffic"]["usedTrafficBytes"] = 3 * GB_TO_BYTES
            assert await _run(quota_engine, panel, subscription.id) == "applied"
            assert await _run(quota_engine, panel, subscription.id) == "not_due"
            assert panel.resets == 1
            assert payload["userTraffic"]["usedTrafficBytes"] == 3 * GB_TO_BYTES
    finally:
        await panel.close()


async def test_retire_expired_review_never_issues_or_claims_a_reset(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _profile(
            quota_engine,
            panel.sdk,
            due_offset=timedelta(minutes=-5),
            expiry_offset=timedelta(minutes=-1),
            status=SubscriptionStatus.EXPIRED,
        ) as subscription:
            panel.store[subscription.remnawave_user_id]["status"] = "EXPIRED"
            review = await _review_attempt(quota_engine, subscription)
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                result = await _resolver(session, panel).system(
                    ReviewTrafficCycleDto(
                        attempt_id=review.attempt_id,
                        action="retire",
                        expected_attempted_at=review.attempted_at,
                        expected_reset_at=None,
                        reason="Paid term ended and no reset remains in flight",
                        no_inflight=True,
                    )
                )
                assert result.outcome == "retired" and result.attempt.state == "retired"
                assert result.attempt.confirmed_at is None
            assert panel.resets == 0
            assert len(await _audit(quota_engine, review.attempt_id)) == 1
            async with AsyncSession(quota_engine) as session:
                stored = await SubscriptionRepository(session).get_by_id(subscription.id)
                assert stored.traffic_cycle_last_reset_at is None
                assert stored.traffic_cycle_next_at == review.due_at + timedelta(days=30)
                assert not await SubscriptionRepository(session).has_open_cycle_reset(
                    review.panel_id
                )
    finally:
        await panel.close()


async def test_profile_guard_separate_pool_leaves_business_connection_available(
    quota_engine: AsyncEngine,
) -> None:
    # A size-one business pool would deadlock if the guard used it too.
    cfg = AppConfig.get()
    business = create_async_engine(cfg.database.dsn, pool_size=1, max_overflow=0, pool_timeout=1)
    locks = create_async_engine(cfg.database.dsn, pool_size=1, max_overflow=0, pool_timeout=1)
    try:
        async with AsyncSession(business, info={PROFILE_LOCK_ENGINE_KEY: locks}) as guarded:
            async with profile_guard(guarded, 9201009):
                async with UnitOfWork(guarded):
                    assert await guarded.scalar(select(1)) == 1
                async with AsyncSession(quota_engine) as other:
                    with pytest.raises(PanelProfileBusyError):
                        async with UnitOfWork(other):
                            await guard_in_transaction(other, 9201009)
                # Same-task nested transaction lock must not conflict with its own guard.
                async with UnitOfWork(guarded):
                    await guard_in_transaction(guarded, 9201009)
        async with AsyncSession(quota_engine) as other:
            async with UnitOfWork(other):
                await guard_in_transaction(other, 9201009)
    finally:
        await business.dispose()
        await locks.dispose()


async def test_unfinished_renewal_fences_other_orders_and_survives_pruning(
    quota_engine: AsyncEngine,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            payload = panel.store[original.remnawave_user_id]
            payload["userTraffic"]["usedTrafficBytes"] = 80 * GB_TO_BYTES
            first = _purchase(buyer, PurchaseType.RENEW, target=original.id)
            second = _purchase(buyer, PurchaseType.RENEW, target=original.id)
            assert first.idempotency_key is not None
            panel.lose_renew_response = True
            with pytest.raises(Exception, match="renewal applied, response lost"):
                await _buy(quota_engine, panel, buyer, first, enabled=True)
            writes = panel.writes
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                repo = SubscriptionRepository(session)
                assert await repo.has_pending_cycle_renewal(original.remnawave_user_id)
                assert not await repo.has_pending_cycle_renewal(
                    original.remnawave_user_id, except_key=first.idempotency_key
                )
                stored = await repo.get_by_id(original.id)
                assert stored.expire_at == original.expire_at
                # A stale pin survives pruning. Roll back the deliberately advanced cutoff.
                await session.execute(
                    update(SubscriptionPurchaseIdempotency)
                    .where(SubscriptionPurchaseIdempotency.key == first.idempotency_key)
                    .values(created_at=datetime_now() - timedelta(days=8))
                )
                await PurchaseIdempotencyRepository(session).delete_stale(
                    datetime_now() - timedelta(days=7)
                )
                assert await repo.has_pending_cycle_renewal(original.remnawave_user_id)
                await session.rollback()
            with pytest.raises(RetryableTaskError, match="Previous paid renewal"):
                await _buy(quota_engine, panel, buyer, second, enabled=True)
            assert panel.writes == writes
            # The first response was lost before the old term ended. A late
            # recovery must preserve its original grid, not start a new one.
            with monkeypatch.context() as patch:
                patch.setattr(
                    "app.modules.subscriptions.usecases.purchase_subscription.renew.datetime_now",
                    lambda: original.expire_at + timedelta(seconds=1),
                )
                renewed = await _buy(quota_engine, panel, buyer, first, enabled=True)
            assert renewed.traffic_cycle_anchor_at == original.traffic_cycle_anchor_at
            assert renewed.traffic_cycle_next_at == original.traffic_cycle_next_at
            async with AsyncSession(quota_engine) as session:
                assert not await SubscriptionRepository(session).has_pending_cycle_renewal(
                    original.remnawave_user_id
                )
            both = await _buy(quota_engine, panel, buyer, second, enabled=True)
            assert abs(both.expire_at - original.expire_at - timedelta(days=60)) < timedelta(
                milliseconds=2
            )
            assert panel.resets == 0
            assert payload["userTraffic"]["usedTrafficBytes"] == 80 * GB_TO_BYTES
    finally:
        await panel.close()


async def test_early_renew_does_not_enable_limited_panel_with_stale_active_row(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            payload = panel.store[original.remnawave_user_id]
            payload["status"] = "LIMITED"
            payload["userTraffic"]["usedTrafficBytes"] = 100 * GB_TO_BYTES
            renewed = await _buy(
                quota_engine,
                panel,
                buyer,
                _purchase(buyer, PurchaseType.RENEW, target=original.id),
                enabled=True,
            )
            assert renewed.expire_at > original.expire_at
            assert payload["status"] == "LIMITED"
            assert payload["userTraffic"]["usedTrafficBytes"] == 100 * GB_TO_BYTES
            assert panel.resets == 0
    finally:
        await panel.close()


async def test_expired_panel_status_does_not_admit_due_reset(quota_engine: AsyncEngine) -> None:
    panel = _Panel()
    try:
        async with _profile(quota_engine, panel.sdk) as original:
            panel.store[original.remnawave_user_id]["status"] = "EXPIRED"
            assert await _run(quota_engine, panel, original.id) == "panel_drift"
            assert panel.resets == 0
    finally:
        await panel.close()


async def test_revocation_and_account_block_are_fenced_by_profile_guard(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _profile(quota_engine, panel.sdk) as original:
            async with AsyncSession(quota_engine, expire_on_commit=False) as guard_session:

                async def revoke_and_block() -> None:
                    async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                        with pytest.raises(PanelProfileBusyError):
                            async with UnitOfWork(session):
                                await PanelSubscriptionRevoker(
                                    SubscriptionRepository(session), panel.sdk
                                ).revoke(original)
                        with pytest.raises(PanelProfileBusyError):
                            async with UnitOfWork(session):
                                await UserRepository(session).set_blocked(original.user_id, True)

                before = panel.writes
                async with profile_guard(guard_session, original.remnawave_user_id):
                    await asyncio.create_task(revoke_and_block())
                assert panel.writes == before
                assert original.remnawave_user_id in panel.store
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                async with UnitOfWork(session):
                    updated = await UserRepository(session).set_blocked(original.user_id, True)
                    assert updated is not None and updated.is_blocked
            assert await _run(quota_engine, panel, original.id) == "ineligible"
            assert panel.resets == 0
    finally:
        await panel.close()


def _recovery(session: AsyncSession, panel: _Panel) -> RecoverTerminalRenewalUseCase:
    repo = SubscriptionRepository(session)
    return RecoverTerminalRenewalUseCase(
        repo,
        RenewalRecoveryRepository(session),
        SettingsRepository(session),
        panel.sdk,
        SubscriptionLifecycleService(repo, CreditSegmentRepository(session)),
        UnitOfWork(session),
    )


async def _recover_renewal(
    engine: AsyncEngine,
    panel: _Panel,
    data: RenewalRecoveryCommand,
) -> RenewalRecoveryResult:
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        return await _recovery(session, panel).system(data)


async def _order(
    engine: AsyncEngine,
    buyer: UserDto,
    subscription: SubscriptionDto,
    status: TransactionStatus = TransactionStatus.PAID,
) -> tuple[PurchaseSubscriptionDto, int]:
    data = replace(
        _purchase(buyer, PurchaseType.RENEW, target=subscription.id),
        idempotency_key=uuid4().hex,
    )
    assert data.idempotency_key is not None
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        repo = TransactionRepository(session)
        async with UnitOfWork(session):
            order = await repo.create(
                CreateTransactionDto(
                    channel=PurchaseChannel.CABINET,
                    user_id=buyer.id,
                    plan_id=None,
                    plan_snapshot=data.plan_snapshot,
                    duration_days=data.duration_days,
                    currency=data.currency,
                    purchase_type=PurchaseType.RENEW,
                    target_subscription_id=subscription.id,
                    gateway_type=PaymentGatewayType.YOOKASSA,
                    base_price=data.price_paid,
                    final_price=data.price_paid,
                    anchor_base_price=data.price_paid,
                    anchor_final_price=data.price_paid,
                    discount_percent=0,
                    discount_source=DiscountSource.NONE,
                    customer_email=None,
                    idempotency_key=data.idempotency_key,
                    expires_at=datetime_now() + timedelta(minutes=30),
                )
            )
            if status is not TransactionStatus.PENDING:
                assert await repo.mark_status_if(
                    order.id, status, current=frozenset({TransactionStatus.PENDING})
                )
    return data, order.id


async def _status(
    engine: AsyncEngine,
    order_id: int,
    before: TransactionStatus,
    after: TransactionStatus,
) -> None:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        async with UnitOfWork(session):
            assert await TransactionRepository(session).mark_status_if(
                order_id, after, current=frozenset({before})
            )


async def _pin(
    engine: AsyncEngine,
    order: PurchaseSubscriptionDto,
    subscription: SubscriptionDto,
    expire_at: datetime,
) -> datetime:
    assert order.idempotency_key is not None
    async with AsyncSession(engine, expire_on_commit=False, autoflush=False) as session:
        repo = PurchaseIdempotencyRepository(session)
        async with UnitOfWork(session):
            token = await repo.claim(order.idempotency_key, stale_after=timedelta(minutes=5))
            assert token is not None
            assert await repo.pin_renew_expire_at(
                order.idempotency_key, expire_at, 30, None, token, subscription_id=subscription.id
            )
            return token


def _resolve_command(inspected: RenewalRecoveryResult) -> RenewalRecoveryCommand:
    assert inspected.pending is not None and inspected.panel is not None
    assert inspected.available_action is not None
    return RenewalRecoveryCommand(
        order_id=inspected.order_id,
        action=inspected.available_action,
        expected_claim_at=inspected.pending.claimed_at,
        expected_pinned_expire_at=inspected.pending.pinned_expire_at,
        expected_panel_expire_at=inspected.panel.expire_at,
        expected_panel_status=inspected.panel.status,
        expected_reset_at=inspected.panel.reset_at,
        expected_used_bytes=inspected.panel.used_bytes,
        no_inflight=True,
        reason="Verified provider and panel logs; no request is in flight",
    )


async def _pin_audit(engine: AsyncEngine, order_id: int) -> list[RenewalPinResolution]:
    async with AsyncSession(engine, expire_on_commit=False) as session:
        return list(
            await session.scalars(
                select(RenewalPinResolution).where(RenewalPinResolution.order_id == order_id)
            )
        )


async def test_refunded_lost_renewal_restores_original_expiry_and_releases_fence(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            data, order_id = await _order(quota_engine, buyer, original)
            assert data.idempotency_key is not None
            payload = panel.store[original.remnawave_user_id]
            payload["userTraffic"]["usedTrafficBytes"] = 80 * GB_TO_BYTES
            panel.lose_renew_response = True
            with pytest.raises(Exception, match="renewal applied, response lost"):
                await _buy(quota_engine, panel, buyer, data, enabled=True)
            await _status(
                quota_engine, order_id, TransactionStatus.PAID, TransactionStatus.REFUNDED
            )
            inspected = await _recover_renewal(
                quota_engine, panel, RenewalRecoveryCommand(order_id=order_id)
            )
            assert inspected.available_action == "restore_expiry"
            command = _resolve_command(inspected)
            writes = panel.writes
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                listed = await ListTerminalRenewalsUseCase(
                    RenewalRecoveryRepository(session), UnitOfWork(session)
                ).system(10)
                assert [item.order_id for item in listed] == [order_id]
            with pytest.raises(ValueError, match="cannot still execute"):
                await _recover_renewal(quota_engine, panel, replace(command, no_inflight=False))
            with pytest.raises(ValueError, match="evidence changed"):
                await _recover_renewal(
                    quota_engine, panel, replace(command, expected_used_bytes=81 * GB_TO_BYTES)
                )
            assert panel.writes == writes
            # The compensating PATCH can itself lose a response. Its pin and
            # lack of an audit entry must survive until a fresh inspection.
            panel.lose_renew_response = True
            with pytest.raises(Exception, match="renewal applied, response lost"):
                await _recover_renewal(quota_engine, panel, command)
            assert await _pin_audit(quota_engine, order_id) == []
            async with AsyncSession(quota_engine) as session:
                assert await SubscriptionRepository(session).has_pending_cycle_renewal(
                    original.remnawave_user_id
                )
            verified = await _recover_renewal(
                quota_engine, panel, RenewalRecoveryCommand(order_id=order_id)
            )
            assert verified.available_action == "verify"
            command = _resolve_command(verified)
            writes = panel.writes
            assert (await _recover_renewal(quota_engine, panel, command)).outcome == "resolved"
            assert (
                await _recover_renewal(quota_engine, panel, command)
            ).outcome == "already_resolved"
            assert panel.writes == writes
            audit = await _pin_audit(quota_engine, order_id)
            assert len(audit) == 1
            assert audit[0].order_status == "REFUNDED"
            assert audit[0].paid_expire_at == original.expire_at
            assert audit[0].used_before == audit[0].used_after == 80 * GB_TO_BYTES
            assert panel.resets == 0
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                repo = SubscriptionRepository(session)
                assert not await repo.has_pending_cycle_renewal(original.remnawave_user_id)
                stored = await repo.get_by_id(original.id)
                assert stored.expire_at == original.expire_at
                assert stored.traffic_cycle_next_at == original.traffic_cycle_next_at
                # A redelivered native refund rollback has nothing left to undo.
                rollback = PurchaseRollbackService(
                    repo,
                    UserRepository(session),
                    SubscriptionLifecycleService(repo, CreditSegmentRepository(session)),
                    PanelSubscriptionRevoker(repo, panel.sdk),
                    PricingRepository(session),
                    panel.sdk,
                    PurchaseIdempotencyRepository(session),
                    RecordingEventPublisher(),
                    UnitOfWork(session),
                )
                refund = PurchaseRollbackDto(
                    purchase_type=PurchaseType.RENEW,
                    target_subscription_id=original.id,
                    fulfilled_subscription_id=None,
                    duration_days=30,
                    price_paid=data.price_paid,
                    currency=data.currency,
                    has_later_paid_order=False,
                    idempotency_key=data.idempotency_key,
                )
                assert (await rollback.preview(refund)).available
                await rollback.rollback(buyer, refund)
                assert panel.writes == writes
            with pytest.raises(OrderNotPaidError):
                await _buy(quota_engine, panel, buyer, data, enabled=True)
            renewed = await _buy(
                quota_engine,
                panel,
                buyer,
                _purchase(buyer, PurchaseType.RENEW, target=original.id),
                enabled=True,
            )
            assert abs(renewed.expire_at - original.expire_at - timedelta(days=30)) < timedelta(
                milliseconds=2
            )
            assert (
                panel.resets == 0 and payload["userTraffic"]["usedTrafficBytes"] == 80 * GB_TO_BYTES
            )
    finally:
        await panel.close()


@pytest.mark.parametrize("terminal", [TransactionStatus.CANCELED, TransactionStatus.FAILED])
async def test_late_payment_after_terminal_resolution_uses_fresh_claim(
    quota_engine: AsyncEngine,
    terminal: TransactionStatus,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            data, order_id = await _order(quota_engine, buyer, original)
            assert data.idempotency_key is not None
            old_pin = original.expire_at + timedelta(days=30)
            old_token = await _pin(quota_engine, data, original, old_pin)
            # Simulate the confirmed terminal state. Native CANCELED/FAILED
            # can still be superseded by a verified late provider payment.
            await _status(quota_engine, order_id, TransactionStatus.PAID, terminal)
            command = _resolve_command(
                await _recover_renewal(
                    quota_engine, panel, RenewalRecoveryCommand(order_id=order_id)
                )
            )
            assert command.action == "verify"
            assert (await _recover_renewal(quota_engine, panel, command)).outcome == "resolved"
            intermediate = await _buy(
                quota_engine,
                panel,
                buyer,
                _purchase(buyer, PurchaseType.RENEW, target=original.id),
                enabled=True,
            )
            await _status(quota_engine, order_id, terminal, TransactionStatus.PAID)
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                async with UnitOfWork(session):
                    fresh_token = await PurchaseIdempotencyRepository(session).claim(
                        data.idempotency_key, stale_after=timedelta(minutes=5)
                    )
                    assert fresh_token is not None and fresh_token != old_token
                with pytest.raises(SupersededError):
                    async with UnitOfWork(session):
                        await PurchaseIdempotencyRepository(session).check_claim(
                            data.idempotency_key, old_token
                        )
                async with UnitOfWork(session):
                    await PurchaseIdempotencyRepository(session).release(
                        data.idempotency_key, fresh_token
                    )
            restored = await _buy(quota_engine, panel, buyer, data, enabled=True)
            assert abs(
                restored.expire_at - intermediate.expire_at - timedelta(days=30)
            ) < timedelta(milliseconds=2)
            assert restored.traffic_cycle_anchor_at == original.traffic_cycle_anchor_at
            assert panel.resets == 0
            assert len(await _pin_audit(quota_engine, order_id)) == 1
    finally:
        await panel.close()


async def test_terminal_renewal_refuses_new_paid_status_and_unrelated_panel_expiry(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            data, order_id = await _order(quota_engine, buyer, original)
            pinned = original.expire_at + timedelta(days=30)
            await _pin(quota_engine, data, original, pinned)
            await _status(
                quota_engine, order_id, TransactionStatus.PAID, TransactionStatus.CANCELED
            )
            command = _resolve_command(
                await _recover_renewal(
                    quota_engine, panel, RenewalRecoveryCommand(order_id=order_id)
                )
            )
            await _status(
                quota_engine, order_id, TransactionStatus.CANCELED, TransactionStatus.PAID
            )
            writes = panel.writes
            with pytest.raises(ValueError, match="order_not_terminal"):
                await _recover_renewal(quota_engine, panel, command)
            await _status(
                quota_engine, order_id, TransactionStatus.PAID, TransactionStatus.REFUNDED
            )
            panel.store[original.remnawave_user_id]["expireAt"] = (
                pinned + timedelta(days=1)
            ).isoformat()
            held = await _recover_renewal(
                quota_engine, panel, RenewalRecoveryCommand(order_id=order_id)
            )
            assert held.outcome == "held" and held.blocker == "projection_mismatch"
            assert panel.writes == writes and await _pin_audit(quota_engine, order_id) == []
            async with AsyncSession(quota_engine) as session:
                assert await SubscriptionRepository(session).has_pending_cycle_renewal(
                    original.remnawave_user_id
                )
    finally:
        await panel.close()


async def test_terminal_lapsed_renewal_disables_unpaid_extension_and_next_payment_restarts(
    quota_engine: AsyncEngine,
) -> None:
    panel = _Panel()
    try:
        async with _buyer(quota_engine) as buyer:
            original = await _buy(quota_engine, panel, buyer, _purchase(buyer), enabled=True)
            past = datetime_now() - timedelta(days=1)
            async with AsyncSession(quota_engine, expire_on_commit=False) as session:
                await session.execute(
                    update(Subscription)
                    .where(Subscription.id == original.id)
                    .values(expire_at=past, status=SubscriptionStatus.EXPIRED)
                )
                await session.commit()
                original = await SubscriptionRepository(session).get_by_id(original.id)
            data, order_id = await _order(quota_engine, buyer, original)
            pinned = datetime_now() + timedelta(days=30)
            await _pin(quota_engine, data, original, pinned)
            payload = panel.store[original.remnawave_user_id]
            payload["expireAt"] = pinned.isoformat()
            payload["status"] = "ACTIVE"
            payload["userTraffic"]["usedTrafficBytes"] = 100 * GB_TO_BYTES
            await _status(
                quota_engine, order_id, TransactionStatus.PAID, TransactionStatus.REFUNDED
            )
            command = _resolve_command(
                await _recover_renewal(
                    quota_engine, panel, RenewalRecoveryCommand(order_id=order_id)
                )
            )
            assert command.action == "disable_expired"
            result = await _recover_renewal(quota_engine, panel, command)
            assert result.outcome == "resolved" and payload["status"] == "DISABLED"
            async with AsyncSession(quota_engine) as session:
                stored = await SubscriptionRepository(session).get_by_id(original.id)
                assert stored.disabled_by_expiry and stored.expire_at == past
                assert not await SubscriptionRepository(session).has_pending_cycle_renewal(
                    original.remnawave_user_id
                )
            assert (
                panel.resets == 0
                and payload["userTraffic"]["usedTrafficBytes"] == 100 * GB_TO_BYTES
            )
            renewed = await _buy(
                quota_engine,
                panel,
                buyer,
                _purchase(buyer, PurchaseType.RENEW, target=original.id),
                enabled=True,
            )
            assert renewed.traffic_cycle_next_at == renewed.traffic_cycle_anchor_at
            assert not renewed.disabled_by_expiry
            assert await _run(quota_engine, panel, renewed.id) == "applied"
            assert panel.resets == 1
    finally:
        await panel.close()
