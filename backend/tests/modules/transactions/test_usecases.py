import asyncio
import contextlib
import dataclasses
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Final, Optional
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from redis.asyncio import Redis
from remnapy import RemnawaveSDK
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from app.core.config import AppConfig
from app.core.db.models import (
    CurrencyRate,
    EventOutboxEntry,
    Plan,
    PricingSettings,
    RecurringPayment,
    ShopSettings,
    Subscription,
    Transaction,
    User,
)
from app.core.db.uow import UnitOfWork
from app.core.enums import (
    CaptchaMode,
    Currency,
    DiscountSource,
    LegalAcceptanceTrigger,
    LegalDocumentKind,
    Locale,
    PaymentGatewayType,
    PaymentMethodKind,
    PlanAvailability,
    PlanType,
    PromocodeRewardType,
    PurchaseChannel,
    PurchaseType,
    Role,
    SubscriptionStatus,
    TransactionStatus,
)
from app.core.error_codes import ErrorCode
from app.core.exceptions import (
    ConflictError,
    NotFoundError,
    PaymentGatewayError,
    PermissionDeniedError,
    ValidationError,
)
from app.core.ports import EventPublisher
from app.core.utils.time import datetime_now
from app.modules.gateways.repository import GatewayRepository
from app.modules.legal import LegalAcceptanceRecorder
from app.modules.legal.dto import CreateLegalRevisionDto
from app.modules.legal.repository import LegalRepository
from app.modules.plans.dto import (
    CreatePlanDto,
    PlanAccessDto,
    PlanDto,
    PlanSquadsDto,
    SetPlanDurationDto,
    UpdatePlanDiscountDto,
    UpdatePlanDto,
)
from app.modules.plans.repository import PlanRepository
from app.modules.pricing import PricingRepository
from app.modules.promocodes.availability import PromocodeLivenessCheck
from app.modules.promocodes.dto import CreatePromocodeDto, UpdatePromocodeDto
from app.modules.promocodes.repository import PromocodeRepository
from app.modules.referrals import ReferralRepository
from app.modules.settings import GetAccessSettingsUseCase, telegram_status
from app.modules.settings.dto import (
    UpdateAccessSettingsDto,
    UpdateBotRequirementsDto,
    UpdateBotSettingsDto,
    UpdateShopSettingsDto,
)
from app.modules.settings.repository import SettingsRepository
from app.modules.subscriptions import SubscriptionRepository
from app.modules.subscriptions.dto import CreateSubscriptionDto
from app.modules.subscriptions.idempotency_repository import PurchaseIdempotencyRepository
from app.modules.subscriptions.trial_captcha import TrialCaptcha
from app.modules.subscriptions.usecases.purchase_subscription import STALE_CLAIM_AFTER
from app.modules.transactions.api.schemas import CreateCheckoutRequest
from app.modules.transactions.checkout_pricing import CheckoutPricer
from app.modules.transactions.dto import (
    CreateCheckoutDto,
    CreateTestPaymentDto,
    PaymentTextDto,
    TransactionDto,
)
from app.modules.transactions.gateways.base import PaymentIntent
from app.modules.transactions.gateways.factory import PaymentGatewayFactory
from app.modules.transactions.gateways.registry import GATEWAY_REGISTRY
from app.modules.transactions.repository import TransactionRepository
from app.modules.transactions.usecases import CreateCheckoutUseCase, CreateTestPaymentUseCase
from app.modules.transactions.waitlist_repository import WaitlistRepository
from app.modules.translations import TranslationRepository
from app.modules.users import UserRepository
from app.modules.users.dto import CreateUserDto, UpdateUserDto, UserDto
from tests.fakes.dispatch import RecordingDispatch
from tests.fakes.events import RecordingEventPublisher
from tests.fakes.payment_texts import FixedPaymentTexts
from tests.fakes.recurring import make_recurring_checkout
from tests.fakes.telegram_bot import FakeBotSession, use_fake_bot
from tests.modules.settings.factories import SHOP_SETTINGS_FIELDS
from tests.modules.subscriptions.factories import (
    add_paid_term,
    make_change_credit_calculator,
    make_eligibility,
    make_plan_snapshot,
)
from tests.modules.transactions.test_repository import _order_dto as _repository_order_dto

_SHOP_FIELDS: Final[set[str]] = {field.name for field in dataclasses.fields(UpdateShopSettingsDto)}


class _FakeGateway:
    def __init__(self, *, confirmation_url: str = "https://yookassa.ru/pay/fake") -> None:
        self.confirmation_url = confirmation_url
        self.create_payment_calls: list[TransactionDto] = []

    async def create_payment(self, order: TransactionDto, text: PaymentTextDto) -> PaymentIntent:
        self.create_payment_calls.append(order)
        # a later payment gets its own id, as the provider's would
        calls = len(self.create_payment_calls)
        return PaymentIntent(
            confirmation_url=self.confirmation_url,
            provider_payment_id="yk-fake-id" if calls == 1 else f"yk-fake-id-{calls}",
        )


class _FakeFactory(PaymentGatewayFactory):
    def __init__(self, gateway: _FakeGateway) -> None:
        self._gateway = gateway

    def build(self, gateway_type, settings, return_url=None):  # type: ignore[no-untyped-def]
        self.settings = settings
        self.return_url = return_url
        return self._gateway  # type: ignore[return-value]


@pytest.fixture
def fake_gateway() -> _FakeGateway:
    return _FakeGateway()


@pytest.fixture
async def _active_yookassa(gateway_repository: GatewayRepository, uow: UnitOfWork) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA, {"shop_id": "1", "api_key": "k"}
        )
        await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)


def _test_payment(
    gateway_type: PaymentGatewayType, channel: PurchaseChannel = PurchaseChannel.BOT
) -> CreateTestPaymentDto:
    return CreateTestPaymentDto(gateway_type=gateway_type, channel=channel)


@pytest.fixture
def purchase_dispatch() -> RecordingDispatch:
    return RecordingDispatch()


@pytest.fixture
def create_checkout_use_case(
    plan_repository: PlanRepository,
    user_repository: UserRepository,
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    subscription_repository: SubscriptionRepository,
    settings_repository: SettingsRepository,
    referral_repository: ReferralRepository,
    pricing_repository: PricingRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
    purchase_dispatch: RecordingDispatch,
    promocode_repository: PromocodeRepository,
    waitlist_repository: WaitlistRepository,
    config: AppConfig,
    event_publisher: EventPublisher,
    legal_repository: LegalRepository,
    translation_repository: TranslationRepository,
    remnawave_sdk: RemnawaveSDK,
    redis: Redis,
) -> CreateCheckoutUseCase:
    return CreateCheckoutUseCase(
        CheckoutPricer(
            plan_repository,
            user_repository,
            make_eligibility(plan_repository.session),
            pricing_repository,
            uow,
            PromocodeLivenessCheck(promocode_repository),
            subscription_repository,
            SettingsRepository(plan_repository.session),
            make_change_credit_calculator(plan_repository.session, remnawave_sdk),
            gateway_repository,
            TransactionRepository(plan_repository.session),
        ),
        user_repository,
        gateway_repository,
        transaction_repository,
        subscription_repository,
        make_eligibility(plan_repository.session),
        uow,
        _FakeFactory(fake_gateway),
        purchase_dispatch,
        GetAccessSettingsUseCase(settings_repository, uow),
        waitlist_repository,
        settings_repository,
        config,
        event_publisher,
        LegalAcceptanceRecorder(legal_repository, translation_repository),
        FixedPaymentTexts(),
        make_recurring_checkout(plan_repository.session),
        TrialCaptcha(redis),
    )


@pytest.fixture
async def actor(user_repository: UserRepository) -> UserDto:
    return await user_repository.create(CreateUserDto(name="checkout-buyer", telegram_id=700_001))


@pytest.fixture
async def plan(plan_repository: PlanRepository) -> PlanDto:
    created = await plan_repository.create(
        CreatePlanDto(
            public_code="checkout-test-plan",
            name="Checkout Test Plan",
            type=PlanType.BOTH,
            traffic_limit=100,
            device_limit=3,
        )
    )
    await plan_repository.set_durations(
        created.id, [SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("500.00"))]
    )
    await plan_repository.update_squads(
        created.id, PlanSquadsDto(internal_squads=[uuid4()], external_squad=None)
    )
    return await plan_repository.update(UpdatePlanDto(plan_id=created.id, is_active=True))


async def test_create_checkout_creates_a_pending_order_and_returns_confirmation_url(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    result = await create_checkout_use_case(
        actor,
        CreateCheckoutDto(
            channel=PurchaseChannel.CABINET,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
        ),
    )

    assert result.confirmation_url == fake_gateway.confirmation_url
    assert len(fake_gateway.create_payment_calls) == 1


async def test_checkout_stores_channel(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    result = await create_checkout_use_case(
        actor,
        CreateCheckoutDto(
            channel=PurchaseChannel.BOT,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
        ),
    )

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.channel is PurchaseChannel.BOT


@pytest.mark.parametrize(("in_telegram", "account"), [(True, "1"), (False, "2")])
async def test_checkout_stores_the_yookassa_shop_of_its_channel(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    in_telegram: bool,
    account: str,
) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA,
            {"cabinet_shop_enabled": "true", "cabinet_shop_id": "2", "cabinet_api_key": "k2"},
        )
        await gateway_repository.set_channels(
            PaymentGatewayType.YOOKASSA, telegram_enabled=True, cabinet_enabled=True
        )

    result = await create_checkout_use_case(
        actor,
        CreateCheckoutDto(
            channel=PurchaseChannel.CABINET,
            in_telegram=in_telegram,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
        ),
    )

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.gateway_account == account


async def test_create_checkout_publishes_the_new_order(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    session: AsyncSession,
) -> None:
    result = await create_checkout_use_case(
        actor,
        CreateCheckoutDto(
            channel=PurchaseChannel.CABINET,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
        ),
    )

    row = await session.scalar(
        select(EventOutboxEntry).where(EventOutboxEntry.event_type == "CheckoutCreatedEvent")
    )
    assert row is not None
    assert row.payload["order_id"] == result.order_id
    assert row.payload["user"]["id"] == actor.id
    assert row.payload["gateway_type"] == "YOOKASSA"


async def test_create_checkout_with_100_percent_discount_skips_the_gateway(
    create_checkout_use_case: CreateCheckoutUseCase,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    uow: UnitOfWork,
    purchase_dispatch: RecordingDispatch,
) -> None:
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=100))

    result = await create_checkout_use_case(
        actor,
        CreateCheckoutDto(
            channel=PurchaseChannel.CABINET,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
        ),
    )

    assert result.confirmation_url is None
    assert len(fake_gateway.create_payment_calls) == 0
    assert len(purchase_dispatch.messages) == 1
    assert purchase_dispatch.messages[0]["user_id"] == actor.id
    assert purchase_dispatch.messages[0]["plan_snapshot"]["plan_id"] == plan.id
    assert purchase_dispatch.messages[0]["price_paid"] == "0.00"
    assert purchase_dispatch.messages[0]["idempotency_key"]


async def _seed_subscription(
    subscription_repository: SubscriptionRepository,
    *,
    user_id: int,
    remnawave_user_id: int,
    plan_id: int,
) -> int:
    subscription = await subscription_repository.create(
        CreateSubscriptionDto(
            user_id=user_id,
            remnawave_user_id=remnawave_user_id,
            status=SubscriptionStatus.ACTIVE,
            traffic_limit=100,
            device_limit=3,
            expire_at=datetime_now() + timedelta(days=30),
            url=f"https://example.com/sub/{remnawave_user_id}",
            plan_snapshot=make_plan_snapshot(
                plan_id=plan_id,
                public_code="checkout-test-plan",
                name="Checkout Test Plan",
                price_paid=Decimal("500.00"),
                currency=Currency.RUB,
            ),
        )
    )
    await add_paid_term(subscription_repository.session, subscription)
    return subscription.id


async def test_create_checkout_rejects_a_new_purchase_at_the_subscription_cap(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    session: AsyncSession,
) -> None:
    # No shop_settings row is written here, so the cap is ShopSettingsDto's
    # own default (3).
    for index in range(3):
        await _seed_subscription(
            subscription_repository,
            user_id=actor.id,
            remnawave_user_id=810_000 + index,
            plan_id=plan.id,
        )

    with pytest.raises(ValidationError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )

    order_count = await session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.user_id == actor.id)
    )
    assert order_count == 0


async def test_concurrent_free_checkouts_stop_at_the_cap(
    engine: AsyncEngine, config: AppConfig
) -> None:
    # Separate connections, since an advisory xact lock in one shared session
    # serializes nothing; the seed rows are committed and cleaned up by hand.
    attempts = 3

    async def one_checkout(conn: AsyncConnection, buyer: UserDto, plan_id: int) -> str:
        session = AsyncSession(bind=conn, expire_on_commit=False)
        uow = UnitOfWork(session)
        use_case = CreateCheckoutUseCase(
            CheckoutPricer(
                PlanRepository(session),
                UserRepository(session),
                make_eligibility(session),
                PricingRepository(session),
                uow,
                PromocodeLivenessCheck(PromocodeRepository(session)),
                SubscriptionRepository(session),
                SettingsRepository(session),
                # a fixed-term checkout never reads the panel for its credit
                make_change_credit_calculator(
                    session, RemnawaveSDK(client=httpx.AsyncClient(base_url="http://unused"))
                ),
                GatewayRepository(session),
                TransactionRepository(session),
            ),
            UserRepository(session),
            GatewayRepository(session),
            TransactionRepository(session),
            SubscriptionRepository(session),
            make_eligibility(session),
            uow,
            _FakeFactory(_FakeGateway()),
            RecordingDispatch(),
            GetAccessSettingsUseCase(SettingsRepository(session), uow),
            WaitlistRepository(session),
            SettingsRepository(session),
            config,
            RecordingEventPublisher(),
            LegalAcceptanceRecorder(LegalRepository(session), TranslationRepository(session)),
            FixedPaymentTexts(),
            make_recurring_checkout(session),
            AsyncMock(),
        )
        try:
            await use_case(
                buyer,
                CreateCheckoutDto(
                    channel=PurchaseChannel.CABINET,
                    in_telegram=False,
                    plan_id=plan_id,
                    duration_days=30,
                    currency=Currency.RUB,
                    purchase_type=PurchaseType.NEW,
                    gateway_type=PaymentGatewayType.YOOKASSA,
                ),
            )
            return "ok"
        except ValidationError as error:
            assert error.code is ErrorCode.SUBSCRIPTION_LIMIT_REACHED
            return "rejected"
        finally:
            await session.close()

    # the checkouts commit seed rows into these singletons; a table empty
    # before the test is emptied again afterwards
    singletons = (ShopSettings, CurrencyRate, PricingSettings)
    async with engine.connect() as conn:
        shop_before = await SettingsRepository(
            AsyncSession(bind=conn, expire_on_commit=False)
        ).get_shop_settings()
        empty_before = [
            model
            for model in singletons
            if not await conn.scalar(select(func.count()).select_from(model))
        ]

    try:
        async with contextlib.AsyncExitStack() as stack:
            conns = [await stack.enter_async_context(engine.connect()) for _ in range(attempts + 1)]

            setup = AsyncSession(bind=conns[0], expire_on_commit=False)
            await SettingsRepository(setup).update_shop_settings(
                UpdateShopSettingsDto(
                    **{
                        **shop_before.model_dump(include=_SHOP_FIELDS),
                        "max_active_subscriptions": 1,
                    },
                    fields_set=SHOP_SETTINGS_FIELDS,
                )
            )
            buyer = await UserRepository(setup).create(
                CreateUserDto(name="checkout-cap-buyer", telegram_id=90_211)
            )
            plans = PlanRepository(setup)
            plan = await plans.create(
                CreatePlanDto(
                    public_code="checkout-cap-race",
                    name="checkout-cap-race",
                    type=PlanType.BOTH,
                    traffic_limit=100,
                    device_limit=3,
                )
            )
            await plans.set_durations(
                plan.id, [SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("500.00"))]
            )
            await plans.update_squads(
                plan.id, PlanSquadsDto(internal_squads=[uuid4()], external_squad=None)
            )
            await plans.update_discount(
                UpdatePlanDiscountDto(
                    plan_id=plan.id,
                    discount_percent=100,
                    discount_starts_at=None,
                    discount_ends_at=None,
                    discount_purchase_limit=None,
                )
            )
            await plans.update(UpdatePlanDto(plan_id=plan.id, is_active=True))
            await setup.commit()
            await setup.close()

            results = await asyncio.gather(
                *(one_checkout(conns[i + 1], buyer, plan.id) for i in range(attempts))
            )
            assert results.count("ok") == 1
            assert results.count("rejected") == attempts - 1

            check = AsyncSession(bind=conns[0], expire_on_commit=False)
            orders = await check.scalar(
                select(func.count()).select_from(Transaction).where(Transaction.user_id == buyer.id)
            )
            assert orders == 1
            await check.close()
    finally:
        async with engine.begin() as cleanup:
            buyers = select(User.id).where(User.telegram_id == 90_211)
            await cleanup.execute(delete(Transaction).where(Transaction.user_id.in_(buyers)))
            await cleanup.execute(delete(Plan).where(Plan.public_code == "checkout-cap-race"))
            await cleanup.execute(delete(User).where(User.telegram_id == 90_211))
            for model in empty_before:
                await cleanup.execute(delete(model))
            if ShopSettings not in empty_before:
                await SettingsRepository(AsyncSession(bind=cleanup)).update_shop_settings(
                    UpdateShopSettingsDto(
                        **shop_before.model_dump(include=_SHOP_FIELDS),
                        fields_set=SHOP_SETTINGS_FIELDS,
                    )
                )


async def test_a_provisioned_order_awaiting_its_link_is_not_counted_twice(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    settings_repository: SettingsRepository,
    subscription_repository: SubscriptionRepository,
    idempotency_repository: PurchaseIdempotencyRepository,
    purchase_dispatch: RecordingDispatch,
    fake_gateway: _FakeGateway,
    uow: UnitOfWork,
) -> None:
    async with uow:
        await settings_repository.update_shop_settings(
            UpdateShopSettingsDto(
                max_active_subscriptions=2,
                device_single_reset_enabled=True,
                device_single_reset_cooldown_hours=0,
                device_all_reset_enabled=True,
                device_all_reset_cooldown_hours=0,
                link_reset_enabled=True,
                link_reset_cooldown_hours=0,
                fields_set=SHOP_SETTINGS_FIELDS,
            )
        )
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=100))
    checkout = CreateCheckoutDto(
        channel=PurchaseChannel.CABINET,
        in_telegram=False,
        plan_id=plan.id,
        duration_days=30,
        currency=Currency.RUB,
        purchase_type=PurchaseType.NEW,
        gateway_type=PaymentGatewayType.YOOKASSA,
    )
    await create_checkout_use_case(actor, checkout)

    # the order's fulfilment ran; the reconcile sweep hasn't linked it yet
    key = purchase_dispatch.messages[0]["idempotency_key"]
    async with uow:
        subscription_id = await _seed_subscription(
            subscription_repository, user_id=actor.id, remnawave_user_id=820_000, plan_id=plan.id
        )
        token = await idempotency_repository.claim(key, stale_after=STALE_CLAIM_AFTER)
        await idempotency_repository.link(key, subscription_id, token)
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=0))

    result = await create_checkout_use_case(actor, checkout)

    assert result.confirmation_url == fake_gateway.confirmation_url


async def test_an_open_order_counts_as_history_for_a_new_only_plan(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
) -> None:
    await plan_repository.update_access(
        plan.id,
        PlanAccessDto(
            availability=PlanAvailability.NEW, allowed_telegram_ids=[], allowed_emails=[]
        ),
    )
    checkout = CreateCheckoutDto(
        channel=PurchaseChannel.CABINET,
        in_telegram=False,
        plan_id=plan.id,
        duration_days=30,
        currency=Currency.RUB,
        purchase_type=PurchaseType.NEW,
        gateway_type=PaymentGatewayType.YOOKASSA,
    )

    await create_checkout_use_case(actor, checkout)

    with pytest.raises(NotFoundError) as error:
        await create_checkout_use_case(actor, checkout)
    assert error.value.code is ErrorCode.PLAN_NOT_FOUND


async def test_a_second_paid_trial_order_is_refused_while_the_first_is_open(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
) -> None:
    trial = await plan_repository.update(UpdatePlanDto(plan_id=plan.id, is_trial=True))
    await create_checkout_use_case(actor, _checkout_dto(actor, trial))

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(actor, _checkout_dto(actor, trial))
    assert error.value.code is ErrorCode.TRIAL_NOT_AVAILABLE


async def test_create_checkout_link_plan_requires_its_code(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
) -> None:
    # LINK plans never show up in the catalog; the link's code is the access
    # control. Without it the plan answers exactly like a missing one.
    await plan_repository.update_access(
        plan.id,
        PlanAccessDto(
            availability=PlanAvailability.LINK, allowed_telegram_ids=[], allowed_emails=[]
        ),
    )

    def checkout(code: Optional[str]) -> CreateCheckoutDto:
        return CreateCheckoutDto(
            channel=PurchaseChannel.CABINET,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
            plan_code=code,
        )

    result = await create_checkout_use_case(actor, checkout(plan.public_code))
    assert result.confirmation_url == fake_gateway.confirmation_url

    # a non-ASCII code is just a wrong one, not a crash
    for code in (None, "wrong-code", "код-плана"):
        with pytest.raises(NotFoundError):
            await create_checkout_use_case(actor, checkout(code))


async def test_create_checkout_rejects_an_existing_availability_plan_for_a_fresh_user(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
) -> None:
    await plan_repository.update_access(
        plan.id,
        PlanAccessDto(
            availability=PlanAvailability.EXISTING, allowed_telegram_ids=[], allowed_emails=[]
        ),
    )

    with pytest.raises(NotFoundError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )


async def test_create_checkout_invited_plan_requires_a_referrer(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    referral_repository: ReferralRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
) -> None:
    # Committed, not just flushed: the refused checkout below rolls its own
    # transaction back, which would otherwise take this setup with it.
    async with uow:
        await plan_repository.update_access(
            plan.id,
            PlanAccessDto(
                availability=PlanAvailability.INVITED, allowed_telegram_ids=[], allowed_emails=[]
            ),
        )

    with pytest.raises(NotFoundError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )

    referrer = await user_repository.create(CreateUserDto(name="referrer", telegram_id=700_002))
    await referral_repository.create_referral(
        referrer_id=referrer.id, referred_id=actor.id, level=1
    )

    result = await create_checkout_use_case(
        actor,
        CreateCheckoutDto(
            channel=PurchaseChannel.CABINET,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
        ),
    )

    assert result.confirmation_url == fake_gateway.confirmation_url


async def test_create_checkout_rejects_an_inactive_plan(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
) -> None:
    await plan_repository.update(UpdatePlanDto(plan_id=plan.id, is_active=False))

    with pytest.raises(NotFoundError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )


async def test_create_checkout_renew_rejects_a_target_belonging_to_another_user(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    user_repository: UserRepository,
) -> None:
    other = await user_repository.create(CreateUserDto(name="other-buyer", telegram_id=700_002))
    other_subscription_id = await _seed_subscription(
        subscription_repository,
        user_id=other.id,
        remnawave_user_id=820_001,
        plan_id=plan.id,
    )

    with pytest.raises(ValidationError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.RENEW,
                target_subscription_id=other_subscription_id,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )


async def test_checkout_asks_for_an_email_when_the_gateway_needs_a_receipt(
    create_checkout_use_case: CreateCheckoutUseCase,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA, {"shop_id": "1", "api_key": "k", "vat_code": "1"}
        )
        await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)

    def _dto(email: Optional[str]) -> CreateCheckoutDto:
        return CreateCheckoutDto(
            channel=PurchaseChannel.CABINET,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=PurchaseType.NEW,
            gateway_type=PaymentGatewayType.YOOKASSA,
            customer_email=email,
        )

    with pytest.raises(ValidationError):
        await create_checkout_use_case(actor, _dto(None))

    await create_checkout_use_case(actor, _dto("buyer@example.com"))
    assert fake_gateway.create_payment_calls[0].customer_email == "buyer@example.com"


async def test_checkout_sends_the_shop_payment_email_over_the_customer_one(
    create_checkout_use_case: CreateCheckoutUseCase,
    gateway_repository: GatewayRepository,
    settings_repository: SettingsRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA, {"shop_id": "1", "api_key": "k", "vat_code": "1"}
        )
        await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
        await settings_repository.update_shop_settings(
            UpdateShopSettingsDto(
                payment_email="owner@shop.example", fields_set=frozenset({"payment_email"})
            )
        )

    for email in (None, "buyer@example.com"):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
                customer_email=email,
            ),
        )

    assert [call.customer_email for call in fake_gateway.create_payment_calls] == [
        "owner@shop.example",
        "owner@shop.example",
    ]


async def test_checkout_rejects_an_unimplemented_gateway(
    create_checkout_use_case: CreateCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # every PaymentGatewayType has an adapter, so one is removed to get a
    # miss; the checkout guard reads the real registry, not the fake factory
    monkeypatch.delitem(GATEWAY_REGISTRY, PaymentGatewayType.YOOKASSA)
    # the quote reads the adapter's currency for the minimum before the guard runs
    monkeypatch.setattr(CheckoutPricer, "gateway_min_amount", AsyncMock(return_value=None))
    with pytest.raises(ValidationError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )


async def test_checkout_hands_stars_the_bot_token(
    create_checkout_use_case: CreateCheckoutUseCase,
    gateway_repository: GatewayRepository,
    settings_repository: SettingsRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
    fake_gateway: _FakeGateway,
) -> None:
    async with uow:
        await settings_repository.update_bot_settings(
            UpdateBotSettingsDto(token="123:abc", secret_token="hook-secret")
        )
        await gateway_repository.set_active(PaymentGatewayType.TELEGRAM_STARS, True)

    await create_checkout_use_case(actor, _stars_checkout(plan))

    factory = create_checkout_use_case._gateway_factory
    assert len(fake_gateway.create_payment_calls) == 1
    assert factory.settings["bot_token"] == "123:abc"  # type: ignore[attr-defined]


async def test_a_bot_checkout_returns_the_customer_to_the_bot(
    create_checkout_use_case: CreateCheckoutUseCase,
    settings_repository: SettingsRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    telegram_status._USERNAME_CACHE.clear()
    me = {"id": 123, "is_bot": True, "first_name": "bot", "username": "shop_bot"}
    use_fake_bot(monkeypatch, FakeBotSession({"getMe": me}))
    async with uow:
        await settings_repository.update_bot_settings(
            UpdateBotSettingsDto(token="123:abc", secret_token="hook-secret")
        )

    await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), channel=PurchaseChannel.BOT)
    )

    factory = create_checkout_use_case._gateway_factory
    assert factory.return_url == "https://t.me/shop_bot"  # type: ignore[attr-defined]


def _stars_checkout(plan: PlanDto) -> CreateCheckoutDto:
    return CreateCheckoutDto(
        channel=PurchaseChannel.CABINET,
        in_telegram=True,
        plan_id=plan.id,
        duration_days=30,
        currency=Currency.XTR,
        purchase_type=PurchaseType.NEW,
        gateway_type=PaymentGatewayType.TELEGRAM_STARS,
    )


async def test_checkout_refuses_stars_while_the_bot_has_no_webhook_secret(
    create_checkout_use_case: CreateCheckoutUseCase,
    gateway_repository: GatewayRepository,
    settings_repository: SettingsRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
    fake_gateway: _FakeGateway,
) -> None:
    async with uow:
        await settings_repository.update_bot_settings(UpdateBotSettingsDto(token="123:abc"))
        await gateway_repository.set_active(PaymentGatewayType.TELEGRAM_STARS, True)

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(actor, _stars_checkout(plan))

    assert error.value.code is ErrorCode.GATEWAY_NOT_AVAILABLE
    assert fake_gateway.create_payment_calls == []


async def test_checkout_refuses_stars_before_a_paid_purchase_when_required(
    create_checkout_use_case: CreateCheckoutUseCase,
    gateway_repository: GatewayRepository,
    settings_repository: SettingsRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await settings_repository.update_bot_settings(
            UpdateBotSettingsDto(token="123:abc", secret_token="hook-secret")
        )
        await gateway_repository.update_settings(
            PaymentGatewayType.TELEGRAM_STARS, {"require_paid_purchase": "true"}
        )
        await gateway_repository.set_active(PaymentGatewayType.TELEGRAM_STARS, True)

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(actor, _stars_checkout(plan))

    assert error.value.code is ErrorCode.GATEWAY_NOT_AVAILABLE
    count = await transaction_repository.session.scalar(
        select(func.count()).select_from(Transaction).where(Transaction.user_id == actor.id)
    )
    assert count == 0


async def test_checkout_rejects_an_inactive_gateway(
    create_checkout_use_case: CreateCheckoutUseCase, actor: UserDto, plan: PlanDto
) -> None:
    with pytest.raises(ValidationError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )


async def test_checkout_rejects_a_currency_the_gateway_does_not_settle(
    create_checkout_use_case: CreateCheckoutUseCase, actor: UserDto, plan: PlanDto
) -> None:
    with pytest.raises(ValidationError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.USD,
                purchase_type=PurchaseType.NEW,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )


async def test_test_payment_persists_a_pending_test_order_hidden_from_the_order_list(
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
    _active_yookassa: None,
) -> None:
    owner = await user_repository.create(CreateUserDto(name="owner", role=Role.OWNER))
    use_case = CreateTestPaymentUseCase(
        gateway_repository,
        transaction_repository,
        pricing_repository,
        settings_repository,
        uow,
        _FakeFactory(fake_gateway),
        RecordingEventPublisher(),
        FixedPaymentTexts(),
    )

    result = await use_case(owner, _test_payment(PaymentGatewayType.YOOKASSA))

    assert result.confirmation_url == fake_gateway.confirmation_url
    order = await transaction_repository.get_by_id(result.order_id)
    assert order.is_test
    assert order.channel is PurchaseChannel.CABINET
    assert order.status is TransactionStatus.PENDING
    assert order.external_payment_id == "yk-fake-id"
    assert order.currency is Currency.RUB
    assert await transaction_repository.list_paginated() == ([], 0)


@pytest.mark.parametrize(
    ("channel", "account"), [(PurchaseChannel.BOT, "1"), (PurchaseChannel.CABINET, "2")]
)
async def test_test_payment_goes_to_the_shop_of_the_chosen_channel(
    channel: PurchaseChannel,
    account: str,
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA,
            {
                "shop_id": "1",
                "api_key": "k",
                "cabinet_shop_enabled": "true",
                "cabinet_shop_id": "2",
                "cabinet_api_key": "k2",
            },
        )
        await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    owner = await user_repository.create(CreateUserDto(name="owner", role=Role.OWNER))
    use_case = CreateTestPaymentUseCase(
        gateway_repository,
        transaction_repository,
        pricing_repository,
        settings_repository,
        uow,
        _FakeFactory(fake_gateway),
        RecordingEventPublisher(),
        FixedPaymentTexts(),
    )

    result = await use_case(owner, _test_payment(PaymentGatewayType.YOOKASSA, channel))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.gateway_account == account


async def test_test_payment_stands_in_an_email_when_the_gateway_needs_a_receipt(
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA, {"shop_id": "1", "api_key": "k", "vat_code": "1"}
        )
        await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    owner = await user_repository.create(CreateUserDto(name="owner", role=Role.OWNER))
    use_case = CreateTestPaymentUseCase(
        gateway_repository,
        transaction_repository,
        pricing_repository,
        settings_repository,
        uow,
        _FakeFactory(fake_gateway),
        RecordingEventPublisher(),
        FixedPaymentTexts(),
    )

    await use_case(owner, _test_payment(PaymentGatewayType.YOOKASSA))

    assert fake_gateway.create_payment_calls[0].customer_email == "test@example.com"


async def test_test_payment_rejects_an_unconfigured_gateway(
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
) -> None:
    owner = await user_repository.create(CreateUserDto(name="owner", role=Role.OWNER))
    use_case = CreateTestPaymentUseCase(
        gateway_repository,
        transaction_repository,
        pricing_repository,
        settings_repository,
        uow,
        _FakeFactory(fake_gateway),
        RecordingEventPublisher(),
        FixedPaymentTexts(),
    )

    with pytest.raises(ValidationError):
        await use_case(owner, _test_payment(PaymentGatewayType.YOOKASSA))
    assert fake_gateway.create_payment_calls == []


def _checkout_dto(actor: UserDto, plan: PlanDto) -> CreateCheckoutDto:
    return CreateCheckoutDto(
        channel=PurchaseChannel.CABINET,
        in_telegram=False,
        plan_id=plan.id,
        duration_days=30,
        currency=Currency.RUB,
        purchase_type=PurchaseType.NEW,
        gateway_type=PaymentGatewayType.YOOKASSA,
    )


async def test_checkout_in_telegram_refuses_a_gateway_off_there(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    fake_gateway: _FakeGateway,
) -> None:
    dto = replace(_checkout_dto(actor, plan), channel=PurchaseChannel.BOT, in_telegram=True)

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(actor, dto)
    assert error.value.code is ErrorCode.GATEWAY_NOT_AVAILABLE
    assert fake_gateway.create_payment_calls == []


async def test_checkout_spends_the_purchase_discount_with_the_order(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(purchase_discount=20))

    result = await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.discount_source is DiscountSource.PURCHASE
    assert order.discount_percent == 20
    user = await user_repository.find_by_id(actor.id)
    assert user is not None and user.purchase_discount == 0


async def test_spend_purchase_discount_is_a_one_shot_claim(
    actor: UserDto, user_repository: UserRepository, uow: UnitOfWork
) -> None:
    # two checkouts quoted against the same discount: only one may spend it
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(purchase_discount=20))
        first = await user_repository.spend_purchase_discount(actor.id, 20)
        second = await user_repository.spend_purchase_discount(actor.id, 20)

    assert (first, second) == (True, False)


async def test_a_personal_discount_order_leaves_the_purchase_discount_alone(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    uow: UnitOfWork,
) -> None:
    async with uow:
        await user_repository.update_fields(
            actor.id, UpdateUserDto(personal_discount=30, purchase_discount=10)
        )
    actor = await user_repository.find_by_id(actor.id)  # type: ignore[assignment]

    await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    assert (await user_repository.find_by_id(actor.id)).purchase_discount == 10  # type: ignore[union-attr]


async def _promocode(promocode_repository: PromocodeRepository, code: str, *, live: bool) -> int:
    promo = await promocode_repository.create(
        CreatePromocodeDto(code=code, reward_type=PromocodeRewardType.PURCHASE_DISCOUNT, reward=20)
    )
    if not live:
        await promocode_repository.update(
            UpdatePromocodeDto(promocode_id=promo.id, is_active=False)
        )
    return promo.id


async def test_a_discount_from_a_dead_promocode_is_dropped(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    promocode_repository: PromocodeRepository,
    uow: UnitOfWork,
) -> None:
    dead = await _promocode(promocode_repository, "DEADDISC", live=False)
    async with uow:
        await user_repository.update_fields(
            actor.id, UpdateUserDto(purchase_discount=20, purchase_discount_promocode_id=dead)
        )
    buyer = await user_repository.find_by_id(actor.id)
    assert buyer is not None

    result = await create_checkout_use_case(buyer, _checkout_dto(buyer, plan))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.discount_percent == 0
    user = await user_repository.find_by_id(actor.id)
    assert user is not None
    assert (user.purchase_discount, user.purchase_discount_promocode_id) == (0, None)


async def test_the_live_smaller_discount_applies_when_the_larger_ones_promocode_is_dead(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    promocode_repository: PromocodeRepository,
    uow: UnitOfWork,
) -> None:
    dead = await _promocode(promocode_repository, "DEADBIG", live=False)
    live = await _promocode(promocode_repository, "LIVESMALL", live=True)
    async with uow:
        await user_repository.update_fields(
            actor.id,
            UpdateUserDto(
                personal_discount=30,
                personal_discount_promocode_id=dead,
                purchase_discount=10,
                purchase_discount_promocode_id=live,
            ),
        )
    buyer = await user_repository.find_by_id(actor.id)
    assert buyer is not None

    result = await create_checkout_use_case(buyer, _checkout_dto(buyer, plan))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.discount_percent == 10


async def test_a_personal_promocode_discount_is_not_flagged_as_a_purchase_promocode(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    promocode_repository: PromocodeRepository,
    uow: UnitOfWork,
) -> None:
    live = await _promocode(promocode_repository, "LIVEPERSONAL", live=True)
    async with uow:
        await user_repository.update_fields(
            actor.id, UpdateUserDto(personal_discount=15, personal_discount_promocode_id=live)
        )
    buyer = await user_repository.find_by_id(actor.id)
    assert buyer is not None

    result = await create_checkout_use_case(buyer, _checkout_dto(buyer, plan))

    order = await transaction_repository.get_by_id(result.order_id)
    assert (order.discount_source, order.discount_promocode_id) == (DiscountSource.PERSONAL, live)
    assert order.discount_from_promocode is False


class _FailingGateway(_FakeGateway):
    async def create_payment(self, order: TransactionDto, text: PaymentTextDto) -> PaymentIntent:
        raise RuntimeError("provider down")


class _ChattyGateway(_FakeGateway):
    async def create_payment(self, order: TransactionDto, text: PaymentTextDto) -> PaymentIntent:
        raise PaymentGatewayError('API error: {"merchant_id": 4242, "msg": "bad sign"}')


async def test_a_provider_error_reaches_the_customer_without_the_providers_answer(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    create_checkout_use_case._gateway_factory = _FakeFactory(_ChattyGateway())  # type: ignore[assignment]

    with pytest.raises(PaymentGatewayError) as error:
        await create_checkout_use_case(actor, _checkout_dto(actor, plan))
    assert "merchant_id" not in str(error.value)


async def test_a_gateway_failure_fails_the_order_and_hands_the_discount_back(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(purchase_discount=20))
    create_checkout_use_case._gateway_factory = _FakeFactory(_FailingGateway())  # type: ignore[assignment]

    with pytest.raises(PaymentGatewayError, match="unavailable"):
        await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    orders, _ = await transaction_repository.list_paginated(user_id=actor.id)
    assert [order.status for order in orders] == [TransactionStatus.FAILED]
    restored = await user_repository.find_by_id(actor.id)
    assert restored is not None
    assert (restored.purchase_discount, restored.purchase_discount_promocode_id) == (20, None)


async def test_an_admin_granted_discount_survives(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=15))
    buyer = await user_repository.find_by_id(actor.id)
    assert buyer is not None

    result = await create_checkout_use_case(buyer, _checkout_dto(buyer, plan))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.discount_percent == 15


async def test_create_checkout_renew_refuses_a_disabled_subscription(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_101, plan_id=plan.id
    )
    await subscription_repository.session.execute(
        update(Subscription)
        .where(Subscription.id == subscription_id)
        .values(status=SubscriptionStatus.DISABLED)
    )

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.RENEW,
                target_subscription_id=subscription_id,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )

    assert error.value.code is ErrorCode.SUBSCRIPTION_DISABLED


async def test_create_checkout_renews_a_subscription_the_expiry_rule_switched_off(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_111, plan_id=plan.id
    )
    await subscription_repository.session.execute(
        update(Subscription)
        .where(Subscription.id == subscription_id)
        .values(status=SubscriptionStatus.DISABLED, expiry_disabled_at=datetime_now())
    )

    result = await create_checkout_use_case(actor, _renew_dto(plan, subscription_id))

    assert result.order_id > 0


async def test_create_checkout_refuses_to_renew_an_unlimited_subscription(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_102, plan_id=plan.id
    )
    await subscription_repository.session.execute(
        update(Subscription)
        .where(Subscription.id == subscription_id)
        .values(expire_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
    )

    with pytest.raises(NotFoundError):
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.RENEW,
                target_subscription_id=subscription_id,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )

    assert await transaction_repository.count_open_new_orders(actor.id, datetime_now()) == 0


@pytest.mark.parametrize("purchase_type", [PurchaseType.RENEW, PurchaseType.CHANGE])
async def test_create_checkout_refuses_to_renew_or_change_a_trial(
    purchase_type: PurchaseType,
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_102, plan_id=plan.id
    )
    await subscription_repository.session.execute(
        update(Subscription).where(Subscription.id == subscription_id).values(is_trial=True)
    )

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.BOT,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=purchase_type,
                target_subscription_id=subscription_id,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )

    assert error.value.code is ErrorCode.TRIAL_NOT_RENEWABLE


async def test_create_checkout_refuses_to_renew_a_free_duration(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    await plan_repository.set_durations(
        plan.id,
        [
            SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("0")),
            SetPlanDurationDto(days=90, order_index=1, base_price=Decimal("500.00")),
        ],
    )
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_103, plan_id=plan.id
    )

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(
            actor,
            CreateCheckoutDto(
                channel=PurchaseChannel.CABINET,
                in_telegram=False,
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                purchase_type=PurchaseType.RENEW,
                target_subscription_id=subscription_id,
                gateway_type=PaymentGatewayType.YOOKASSA,
            ),
        )

    assert error.value.code is ErrorCode.FREE_DURATION_NOT_RENEWABLE
    assert await transaction_repository.count_open_new_orders(actor.id, datetime_now()) == 0


def _renew_dto(plan: PlanDto, subscription_id: int) -> CreateCheckoutDto:
    return CreateCheckoutDto(
        channel=PurchaseChannel.BOT,
        in_telegram=False,
        plan_id=plan.id,
        duration_days=30,
        currency=Currency.RUB,
        purchase_type=PurchaseType.RENEW,
        target_subscription_id=subscription_id,
        gateway_type=PaymentGatewayType.YOOKASSA,
    )


@pytest.mark.parametrize(
    "availability", [PlanAvailability.NEW, PlanAvailability.LINK, PlanAvailability.ALLOWED]
)
async def test_create_checkout_renews_an_owned_plan_its_availability_no_longer_admits(
    availability: PlanAvailability,
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_103, plan_id=plan.id
    )
    await plan_repository.update_access(
        plan.id,
        PlanAccessDto(
            availability=availability,
            # someone else's: the buyer was taken off the list
            allowed_telegram_ids=[1] if availability is PlanAvailability.ALLOWED else [],
            allowed_emails=[],
        ),
    )

    result = await create_checkout_use_case(actor, _renew_dto(plan, subscription_id))

    assert result.order_id > 0


@pytest.mark.parametrize(
    ("purchase_type", "previous_name"),
    [(PurchaseType.CHANGE, "Checkout Test Plan"), (PurchaseType.RENEW, None)],
)
async def test_create_checkout_keeps_the_previous_plan_on_a_change_order_only(
    purchase_type: PurchaseType,
    previous_name: Optional[str],
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    # a CHANGE comes from another plan
    owned_plan_id = plan.id if purchase_type is PurchaseType.RENEW else plan.id + 1
    subscription_id = await _seed_subscription(
        subscription_repository,
        user_id=actor.id,
        remnawave_user_id=820_105,
        plan_id=owned_plan_id,
    )

    result = await create_checkout_use_case(
        actor,
        CreateCheckoutDto(
            channel=PurchaseChannel.BOT,
            in_telegram=False,
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            purchase_type=purchase_type,
            target_subscription_id=subscription_id,
            gateway_type=PaymentGatewayType.YOOKASSA,
        ),
    )

    order = await transaction_repository.get_by_id(result.order_id)
    previous = order.previous_plan_snapshot
    assert (previous.name if previous is not None else None) == previous_name


async def test_create_checkout_refuses_to_renew_a_plan_closed_to_renewal(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_104, plan_id=plan.id
    )
    # still on sale: only the renewal is closed
    await plan_repository.update(UpdatePlanDto(plan_id=plan.id, allow_renewal=False))

    with pytest.raises(NotFoundError) as error:
        await create_checkout_use_case(actor, _renew_dto(plan, subscription_id))

    assert error.value.code is ErrorCode.PLAN_NOT_FOUND


async def test_create_checkout_refuses_a_change_to_the_same_plan(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_110, plan_id=plan.id
    )
    # a CHANGE onto its own plan would renew it past allow_renewal
    await plan_repository.update(UpdatePlanDto(plan_id=plan.id, allow_renewal=False))

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(
            actor, replace(_renew_dto(plan, subscription_id), purchase_type=PurchaseType.CHANGE)
        )

    assert error.value.code is ErrorCode.CHANGE_SAME_PLAN


async def test_create_checkout_renews_a_plan_taken_off_sale(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_109, plan_id=plan.id
    )
    await plan_repository.update(UpdatePlanDto(plan_id=plan.id, is_active=False))

    result = await create_checkout_use_case(actor, _renew_dto(plan, subscription_id))

    assert result.order_id > 0


async def test_checkout_with_payments_off_refuses_and_waitlists_the_buyer(
    create_checkout_use_case: CreateCheckoutUseCase,
    settings_repository: SettingsRepository,
    waitlist_repository: WaitlistRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await settings_repository.update_access_settings(
            UpdateAccessSettingsDto(payments_enabled=False)
        )

    for _ in range(2):
        with pytest.raises(PermissionDeniedError) as error:
            await create_checkout_use_case(
                actor,
                CreateCheckoutDto(
                    channel=PurchaseChannel.CABINET,
                    in_telegram=False,
                    plan_id=plan.id,
                    duration_days=30,
                    currency=Currency.RUB,
                    purchase_type=PurchaseType.NEW,
                    gateway_type=PaymentGatewayType.YOOKASSA,
                ),
            )
        assert error.value.code is ErrorCode.PAYMENTS_DISABLED

    async with uow:
        assert await waitlist_repository.claim_batch(100) == [actor.id]


async def test_payments_gate_fires_before_pricing_for_a_full_discount_order(
    create_checkout_use_case: CreateCheckoutUseCase,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    session: AsyncSession,
    actor: UserDto,
    plan: PlanDto,
    purchase_dispatch: RecordingDispatch,
) -> None:
    # the gate runs before the quote, so a free order never gets past it
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=100))
        await settings_repository.update_access_settings(
            UpdateAccessSettingsDto(payments_enabled=False)
        )

    with pytest.raises(PermissionDeniedError) as error:
        await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    assert error.value.code is ErrorCode.PAYMENTS_DISABLED
    assert await session.scalar(select(func.count()).select_from(Transaction)) == 0
    assert purchase_dispatch.messages == []


async def _offer(legal_repository: LegalRepository, locale: Locale, title: str) -> int:
    revision = await legal_repository.add_revision(
        CreateLegalRevisionDto(
            kind=LegalDocumentKind.OFFER,
            locale=locale,
            channel=None,
            title=title,
            body="text",
            created_by=None,
        )
    )
    # documents start hidden
    await legal_repository.update_document(
        LegalDocumentKind.OFFER, show_in_bot=True, show_in_cabinet=True
    )
    return revision.id


async def test_checkout_records_payment_acceptance(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    legal_repository: LegalRepository,
    transaction_repository: TransactionRepository,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    revision_id = await _offer(legal_repository, Locale.EN, "Offer")

    result = await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), legal_locale=Locale.EN)
    )

    [acceptance] = await legal_repository.list_acceptances(actor.id)
    assert acceptance.revision.id == revision_id
    assert acceptance.trigger is LegalAcceptanceTrigger.PAYMENT
    assert acceptance.transaction_id == result.order_id
    order = await transaction_repository.get_by_id(result.order_id)
    assert acceptance.channel is order.channel


async def test_checkout_without_auto_renewal_consent_skips_its_terms(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    legal_repository: LegalRepository,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    offer_id = await _offer(legal_repository, Locale.EN, "Offer")
    await legal_repository.add_revision(
        CreateLegalRevisionDto(
            kind=LegalDocumentKind.RECURRING_TERMS,
            locale=Locale.EN,
            channel=None,
            title="Terms",
            body="text",
            created_by=None,
        )
    )
    await legal_repository.update_document(
        LegalDocumentKind.RECURRING_TERMS, show_in_bot=True, show_in_cabinet=True
    )

    await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), legal_locale=Locale.EN)
    )

    [acceptance] = await legal_repository.list_acceptances(actor.id)
    assert acceptance.revision.id == offer_id


async def test_checkout_uses_legal_locale_over_user_language(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    legal_repository: LegalRepository,
    translation_repository: TranslationRepository,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await translation_repository.add_active_locale(Locale.RU)
    await _offer(legal_repository, Locale.EN, "Offer")
    ru_id = await _offer(legal_repository, Locale.RU, "Оферта")

    await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), legal_locale=Locale.RU)
    )

    [acceptance] = await legal_repository.list_acceptances(actor.id)
    assert acceptance.revision.id == ru_id


async def test_free_checkout_records_acceptance(
    create_checkout_use_case: CreateCheckoutUseCase,
    legal_repository: LegalRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _offer(legal_repository, Locale.EN, "Offer")
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=100))

    result = await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), legal_locale=Locale.EN)
    )

    [acceptance] = await legal_repository.list_acceptances(actor.id)
    assert acceptance.transaction_id == result.order_id


async def test_a_free_order_is_recorded_without_a_gateway(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
    fake_gateway: _FakeGateway,
) -> None:
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=100))
    dto = replace(_checkout_dto(actor, plan), gateway_type=None, in_telegram=True)

    result = await create_checkout_use_case(actor, dto)

    order = await transaction_repository.get_by_id(result.order_id)
    assert (order.gateway_type, order.status) == (None, TransactionStatus.PAID)
    assert fake_gateway.create_payment_calls == []


async def test_a_free_order_goes_in_the_anchor_currency_whatever_was_sent(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=100))
    # YooKassa is off in Telegram and settles RUB; the anchor is USD
    dto = replace(_checkout_dto(actor, plan), in_telegram=True)

    result = await create_checkout_use_case(actor, dto)

    order = await transaction_repository.get_by_id(result.order_id)
    assert (order.currency, order.plan_snapshot.currency) == (Currency.USD, Currency.USD)
    assert order.final_price == 0


async def test_a_paid_order_without_a_gateway_is_refused(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    fake_gateway: _FakeGateway,
) -> None:
    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(
            actor, replace(_checkout_dto(actor, plan), gateway_type=None)
        )

    assert error.value.code is ErrorCode.GATEWAY_REQUIRED
    assert fake_gateway.create_payment_calls == []


async def test_a_free_order_needs_no_gateway_enabled(
    create_checkout_use_case: CreateCheckoutUseCase,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(personal_discount=100))

    result = await create_checkout_use_case(
        actor, replace(_checkout_dto(actor, plan), gateway_type=None)
    )

    order = await transaction_repository.get_by_id(result.order_id)
    assert (order.gateway_type, order.status) == (None, TransactionStatus.PAID)


async def test_failed_gateway_keeps_acceptance_of_failed_order(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    legal_repository: LegalRepository,
    transaction_repository: TransactionRepository,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _offer(legal_repository, Locale.EN, "Offer")
    create_checkout_use_case._gateway_factory = _FakeFactory(_FailingGateway())  # type: ignore[assignment]

    with pytest.raises(PaymentGatewayError):
        await create_checkout_use_case(
            actor, dataclasses.replace(_checkout_dto(actor, plan), legal_locale=Locale.EN)
        )

    orders, _ = await transaction_repository.list_paginated(user_id=actor.id)
    [acceptance] = await legal_repository.list_acceptances(actor.id)
    assert [order.status for order in orders] == [TransactionStatus.FAILED]
    assert acceptance.transaction_id == orders[0].id


async def test_cabinet_checkout_without_legal_locale_records_in_the_customers_language(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    legal_repository: LegalRepository,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _offer(legal_repository, Locale.EN, "Offer")

    await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    assert await legal_repository.list_acceptances(actor.id) != []


async def test_bot_checkout_without_legal_locale_still_records(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    legal_repository: LegalRepository,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _offer(legal_repository, Locale.EN, "Offer")

    await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), channel=PurchaseChannel.BOT)
    )

    assert len(await legal_repository.list_acceptances(actor.id)) == 1


async def test_cabinet_checkout_records_client_ip(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    legal_repository: LegalRepository,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _offer(legal_repository, Locale.EN, "Offer")

    await create_checkout_use_case(
        actor,
        dataclasses.replace(
            _checkout_dto(actor, plan), legal_locale=Locale.EN, client_ip="203.0.113.5"
        ),
    )

    [acceptance] = await legal_repository.list_acceptances(actor.id)
    assert acceptance.ip_address == "203.0.113.5"


def test_unknown_legal_locale_in_a_checkout_request_is_ignored() -> None:
    body = {
        "plan_id": 1,
        "duration_days": 30,
        "currency": "RUB",
        "purchase_type": "NEW",
        "gateway_type": "YOOKASSA",
    }
    assert CreateCheckoutRequest(**body, legal_locale="xx").legal_locale is None  # type: ignore[arg-type]
    assert CreateCheckoutRequest(**body, legal_locale="ru").legal_locale is Locale.RU  # type: ignore[arg-type]


async def test_a_checkout_replacing_an_unpaid_order_frees_its_slot_and_discount(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    # two of the default three slots taken: the first unpaid order holds the last one
    for index in range(2):
        await _seed_subscription(
            subscription_repository,
            user_id=actor.id,
            remnawave_user_id=820_000 + index,
            plan_id=plan.id,
        )
    async with uow:
        await user_repository.update_fields(actor.id, UpdateUserDto(purchase_discount=20))
    first = await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(actor, _checkout_dto(actor, plan))
    assert error.value.code is ErrorCode.SUBSCRIPTION_LIMIT_REACHED

    second = await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), replaces_order_id=first.order_id)
    )

    old = await transaction_repository.get_by_id(first.order_id)
    new = await transaction_repository.get_by_id(second.order_id)
    assert old.status is TransactionStatus.CANCELED
    assert new.status is TransactionStatus.PENDING
    assert new.discount_source is DiscountSource.PURCHASE and new.discount_percent == 20
    user = await user_repository.find_by_id(actor.id)
    assert user is not None and user.purchase_discount == 0


async def test_a_checkout_leaves_an_order_it_does_not_own_alone(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
) -> None:
    other = await user_repository.create(CreateUserDto(name="other", telegram_id=99_001))
    theirs = await create_checkout_use_case(other, _checkout_dto(other, plan))

    await create_checkout_use_case(
        actor, dataclasses.replace(_checkout_dto(actor, plan), replaces_order_id=theirs.order_id)
    )

    assert (await transaction_repository.get_by_id(theirs.order_id)).status is (
        TransactionStatus.PENDING
    )


async def _unlimited_plan(plan_repository: PlanRepository, code: str, price: str) -> PlanDto:
    created = await plan_repository.create(
        CreatePlanDto(
            public_code=code, name=code, type=PlanType.BOTH, traffic_limit=100, device_limit=3
        )
    )
    await plan_repository.set_durations(
        created.id, [SetPlanDurationDto(days=0, order_index=0, base_price=Decimal(price))]
    )
    await plan_repository.update_squads(
        created.id, PlanSquadsDto(internal_squads=[uuid4()], external_squad=None)
    )
    return await plan_repository.update(UpdatePlanDto(plan_id=created.id, is_active=True))


async def _make_unlimited(
    subscription_repository: SubscriptionRepository, subscription_id: int
) -> None:
    await subscription_repository.session.execute(
        update(Subscription)
        .where(Subscription.id == subscription_id)
        .values(expire_at=datetime(2099, 1, 1, tzinfo=timezone.utc))
    )


def _change_to(plan: PlanDto, subscription_id: int) -> CreateCheckoutDto:
    return CreateCheckoutDto(
        channel=PurchaseChannel.CABINET,
        in_telegram=False,
        plan_id=plan.id,
        duration_days=0,
        currency=Currency.RUB,
        purchase_type=PurchaseType.CHANGE,
        target_subscription_id=subscription_id,
        gateway_type=PaymentGatewayType.YOOKASSA,
    )


async def test_checkout_unlimited_to_unlimited_stores_credit(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    # the seeded subscription was paid 500
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_201, plan_id=plan.id
    )
    await _make_unlimited(subscription_repository, subscription_id)
    premium = await _unlimited_plan(plan_repository, "premium-forever", "5000")

    result = await create_checkout_use_case(actor, _change_to(premium, subscription_id))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.change_credit == Decimal("500.00")
    assert order.base_price == Decimal("5000.00")
    assert order.final_price == Decimal("4500")


async def test_checkout_finite_to_unlimited_has_no_credit(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_202, plan_id=plan.id
    )
    premium = await _unlimited_plan(plan_repository, "premium-forever-2", "5000")

    result = await create_checkout_use_case(actor, _change_to(premium, subscription_id))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.change_credit == Decimal("0")
    assert order.final_price == Decimal("5000.00")


async def test_checkout_unlimited_downgrade_is_free_order(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    purchase_dispatch: RecordingDispatch,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_203, plan_id=plan.id
    )
    await _make_unlimited(subscription_repository, subscription_id)
    basic = await _unlimited_plan(plan_repository, "basic-forever", "300")

    result = await create_checkout_use_case(actor, _change_to(basic, subscription_id))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.final_price == Decimal("0")
    assert order.status is TransactionStatus.PAID
    assert fake_gateway.create_payment_calls == []
    assert len(purchase_dispatch.messages) == 1


async def _recurring_attempt(
    session: AsyncSession,
    transaction_repository: TransactionRepository,
    *,
    user_id: int,
    plan_id: int,
    subscription_id: int,
    submitted: bool,
) -> int:
    order = await transaction_repository.create(
        replace(
            _repository_order_dto(user_id=user_id, plan_id=plan_id, idempotency_key="auto-1"),
            purchase_type=PurchaseType.RENEW,
            target_subscription_id=subscription_id,
            is_recurring=True,
        )
    )
    session.add(
        RecurringPayment(
            subscription_id=subscription_id,
            enabled=True,
            pending_transaction_id=order.id,
            submitted_at=datetime_now() if submitted else None,
            next_attempt_at=datetime_now(),
        )
    )
    await session.flush()
    return order.id


async def test_checkout_refused_while_auto_charge_submitted(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_201, plan_id=plan.id
    )
    await _recurring_attempt(
        subscription_repository.session,
        transaction_repository,
        user_id=actor.id,
        plan_id=plan.id,
        subscription_id=subscription_id,
        submitted=True,
    )
    with pytest.raises(ConflictError) as error:
        await create_checkout_use_case(
            actor,
            replace(
                _checkout_dto(actor, plan),
                purchase_type=PurchaseType.RENEW,
                target_subscription_id=subscription_id,
            ),
        )
    assert error.value.code is ErrorCode.RECURRING_PAYMENT_IN_PROGRESS


async def test_checkout_refused_when_auto_charge_is_sent_while_it_prices(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_203, plan_id=plan.id
    )
    order_terms = create_checkout_use_case._order_terms

    async def _worker_sends_meanwhile(*args: Any, **kwargs: Any) -> Any:
        # the automatic charge goes out after the first checks, before the order exists
        await _recurring_attempt(
            subscription_repository.session,
            transaction_repository,
            user_id=actor.id,
            plan_id=plan.id,
            subscription_id=subscription_id,
            submitted=True,
        )
        return await order_terms(*args, **kwargs)

    monkeypatch.setattr(create_checkout_use_case, "_order_terms", _worker_sends_meanwhile)
    with pytest.raises(ConflictError) as error:
        await create_checkout_use_case(
            actor,
            replace(
                _checkout_dto(actor, plan),
                purchase_type=PurchaseType.RENEW,
                target_subscription_id=subscription_id,
            ),
        )
    assert error.value.code is ErrorCode.RECURRING_PAYMENT_IN_PROGRESS


async def test_checkout_allowed_when_reserved_but_not_submitted(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
    transaction_repository: TransactionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_202, plan_id=plan.id
    )
    reserved = await _recurring_attempt(
        subscription_repository.session,
        transaction_repository,
        user_id=actor.id,
        plan_id=plan.id,
        subscription_id=subscription_id,
        submitted=False,
    )
    result = await create_checkout_use_case(
        actor,
        replace(
            _checkout_dto(actor, plan),
            purchase_type=PurchaseType.RENEW,
            target_subscription_id=subscription_id,
        ),
    )
    assert result.order_id != reserved
    assert (await transaction_repository.get_by_id(reserved)).status is TransactionStatus.CANCELED


async def test_test_payment_issues_a_stars_invoice_to_an_admin_with_telegram(
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
) -> None:
    async with uow:
        await settings_repository.update_bot_settings(
            UpdateBotSettingsDto(token="123:abc", secret_token="hook-secret")
        )
    owner = await user_repository.create(
        CreateUserDto(name="owner", role=Role.OWNER, telegram_id=777)
    )
    use_case = CreateTestPaymentUseCase(
        gateway_repository,
        transaction_repository,
        pricing_repository,
        settings_repository,
        uow,
        _FakeFactory(fake_gateway),
        RecordingEventPublisher(),
        FixedPaymentTexts(),
    )

    result = await use_case(owner, _test_payment(PaymentGatewayType.TELEGRAM_STARS))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.is_test
    assert order.currency is Currency.XTR
    assert order.final_price == 1
    assert order.status is TransactionStatus.PENDING


async def test_test_payment_refuses_stars_without_a_linked_telegram(
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
) -> None:
    async with uow:
        await settings_repository.update_bot_settings(
            UpdateBotSettingsDto(token="123:abc", secret_token="hook-secret")
        )
    owner = await user_repository.create(CreateUserDto(name="owner", role=Role.OWNER))
    use_case = CreateTestPaymentUseCase(
        gateway_repository,
        transaction_repository,
        pricing_repository,
        settings_repository,
        uow,
        _FakeFactory(fake_gateway),
        RecordingEventPublisher(),
        FixedPaymentTexts(),
    )

    with pytest.raises(ValidationError) as error:
        await use_case(owner, _test_payment(PaymentGatewayType.TELEGRAM_STARS))

    assert error.value.code is ErrorCode.GATEWAY_TEST_NO_TELEGRAM
    assert fake_gateway.create_payment_calls == []


async def test_checkout_records_the_customers_markup_in_the_order(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    plain = await create_checkout_use_case(actor, _checkout_dto(actor, plan))
    async with uow:
        updated = await user_repository.update_fields(actor.id, UpdateUserDto(markup_percent=25))
    assert updated is not None

    marked = await create_checkout_use_case(updated, _checkout_dto(updated, plan))

    plain_order = await transaction_repository.get_by_id(plain.order_id)
    order = await transaction_repository.get_by_id(marked.order_id)
    assert plain_order.markup_percent == 0
    assert order.markup_percent == 25
    assert order.base_price > plain_order.base_price


async def _set_yookassa_methods(
    gateway_repository: GatewayRepository, uow: UnitOfWork, methods: str
) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA,
            {"shop_id": "1", "api_key": "k", "payment_methods": methods},
        )


async def test_checkout_stores_the_chosen_method(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _set_yookassa_methods(gateway_repository, uow, "SBP,BANK_CARD")

    result = await create_checkout_use_case(
        actor, replace(_checkout_dto(actor, plan), payment_method=PaymentMethodKind.SBP)
    )

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.payment_method is PaymentMethodKind.SBP
    assert fake_gateway.create_payment_calls[0].payment_method is PaymentMethodKind.SBP


@pytest.mark.parametrize("methods", ["", "BANK_CARD,ALL"])
async def test_checkout_refuses_a_method_the_shop_does_not_offer(
    methods: str,
    create_checkout_use_case: CreateCheckoutUseCase,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _set_yookassa_methods(gateway_repository, uow, methods)

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(
            actor, replace(_checkout_dto(actor, plan), payment_method=PaymentMethodKind.SBP)
        )
    assert error.value.code is ErrorCode.GATEWAY_NOT_AVAILABLE
    assert fake_gateway.create_payment_calls == []


async def test_checkout_refuses_a_method_for_another_gateway(
    create_checkout_use_case: CreateCheckoutUseCase,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOMONEY, {"wallet_id": "4100", "secret_key": "s"}
        )
        await gateway_repository.set_active(PaymentGatewayType.YOOMONEY, True)

    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(
            actor,
            replace(
                _checkout_dto(actor, plan),
                gateway_type=PaymentGatewayType.YOOMONEY,
                payment_method=PaymentMethodKind.SBP,
            ),
        )
    assert error.value.code is ErrorCode.GATEWAY_NOT_AVAILABLE
    assert fake_gateway.create_payment_calls == []


async def test_checkout_without_a_method_goes_to_the_full_page_even_without_all(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    # a cabinet a minor behind sends no method
    await _set_yookassa_methods(gateway_repository, uow, "SBP")

    result = await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    assert (await transaction_repository.get_by_id(result.order_id)).payment_method is None


async def test_a_replacing_order_takes_the_newly_chosen_method(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _set_yookassa_methods(gateway_repository, uow, "SBP,BANK_CARD")
    first = await create_checkout_use_case(
        actor, replace(_checkout_dto(actor, plan), payment_method=PaymentMethodKind.BANK_CARD)
    )

    second = await create_checkout_use_case(
        actor,
        replace(
            _checkout_dto(actor, plan),
            payment_method=PaymentMethodKind.SBP,
            replaces_order_id=first.order_id,
        ),
    )

    assert (await transaction_repository.get_by_id(second.order_id)).payment_method is (
        PaymentMethodKind.SBP
    )


async def test_test_payment_sends_the_chosen_method(
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    pricing_repository: PricingRepository,
    settings_repository: SettingsRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
    fake_gateway: _FakeGateway,
    _active_yookassa: None,
) -> None:
    await _set_yookassa_methods(gateway_repository, uow, "SBP")
    owner = await user_repository.create(CreateUserDto(name="owner", role=Role.OWNER))
    use_case = CreateTestPaymentUseCase(
        gateway_repository,
        transaction_repository,
        pricing_repository,
        settings_repository,
        uow,
        _FakeFactory(fake_gateway),
        RecordingEventPublisher(),
        FixedPaymentTexts(),
    )

    result = await use_case(
        owner,
        replace(_test_payment(PaymentGatewayType.YOOKASSA), payment_method=PaymentMethodKind.SBP),
    )

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.payment_method is PaymentMethodKind.SBP
    with pytest.raises(ValidationError) as error:
        await use_case(
            owner,
            replace(
                _test_payment(PaymentGatewayType.YOOKASSA),
                payment_method=PaymentMethodKind.BANK_CARD,
            ),
        )
    assert error.value.code is ErrorCode.GATEWAY_NOT_AVAILABLE


async def _set_markup(
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    method: Optional[PaymentMethodKind],
    percent: str,
) -> None:
    async with uow:
        await gateway_repository.set_markup(PaymentGatewayType.YOOKASSA, method, Decimal(percent))


async def test_checkout_applies_method_markup(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _set_yookassa_methods(gateway_repository, uow, "SBP,BANK_CARD")
    plain = await create_checkout_use_case(
        actor, replace(_checkout_dto(actor, plan), payment_method=PaymentMethodKind.SBP)
    )
    await _set_markup(gateway_repository, uow, PaymentMethodKind.BANK_CARD, "3.5")

    marked = await create_checkout_use_case(
        actor,
        replace(_checkout_dto(actor, plan), payment_method=PaymentMethodKind.BANK_CARD),
    )

    plain_order = await transaction_repository.get_by_id(plain.order_id)
    order = await transaction_repository.get_by_id(marked.order_id)
    assert plain_order.method_markup_percent == 0
    assert order.method_markup_percent == Decimal("3.50")
    assert order.final_price > plain_order.final_price
    assert fake_gateway.create_payment_calls[-1].final_price == order.final_price
    # the gateway's fee isn't the plan's price: a later change credits what the plan cost
    assert order.plan_snapshot.price_paid == plain_order.final_price
    assert order.base_price == plain_order.base_price


async def test_checkout_yookassa_without_method_uses_all_methods_row(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    await _set_markup(gateway_repository, uow, PaymentMethodKind.BANK_CARD, "3.5")
    await _set_markup(gateway_repository, uow, None, "2")

    result = await create_checkout_use_case(actor, _checkout_dto(actor, plan))

    order = await transaction_repository.get_by_id(result.order_id)
    assert order.method_markup_percent == Decimal("2.00")


async def test_checkout_refuses_stale_expected_price_after_markup_change(
    create_checkout_use_case: CreateCheckoutUseCase,
    transaction_repository: TransactionRepository,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    _active_yookassa: None,
    fake_gateway: _FakeGateway,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    first = await create_checkout_use_case(actor, _checkout_dto(actor, plan))
    shown = (await transaction_repository.get_by_id(first.order_id)).final_price
    await _set_markup(gateway_repository, uow, None, "3.5")
    calls = len(fake_gateway.create_payment_calls)

    with pytest.raises(ConflictError) as error:
        await create_checkout_use_case(
            actor,
            replace(
                _checkout_dto(actor, plan), expected_price=shown, replaces_order_id=first.order_id
            ),
        )

    assert error.value.code is ErrorCode.PRICE_CHANGED
    assert len(fake_gateway.create_payment_calls) == calls


async def test_free_bot_checkout_requires_captcha(
    create_checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    settings_repository: SettingsRepository,
    plan_repository: PlanRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
    redis: Redis,
) -> None:
    trial = await plan_repository.update(UpdatePlanDto(plan_id=plan.id, is_trial=True))
    await plan_repository.set_durations(
        trial.id, [SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("0"))]
    )
    async with uow:
        await settings_repository.update_bot_requirements(
            UpdateBotRequirementsDto(
                channel_required=False,
                channel_id=None,
                channel_url=None,
                trial_channel_guard=False,
                trial_captcha_enabled=True,
                trial_captcha_mode=CaptchaMode.ALWAYS,
            )
        )
    dto = replace(
        _checkout_dto(actor, trial),
        channel=PurchaseChannel.BOT,
        gateway_type=None,
        in_telegram=True,
    )
    with pytest.raises(ValidationError) as error:
        await create_checkout_use_case(actor, dto)
    assert error.value.code == ErrorCode.CAPTCHA_FAILED
    reloaded = await user_repository.find_by_id(actor.id)
    assert reloaded is not None and reloaded.is_trial_available
    captcha = TrialCaptcha(redis)
    challenge = await captcha.challenge(actor.id)
    assert challenge is not None
    await captcha.answer(actor.id, challenge.nonce, challenge.answer)
    result = await create_checkout_use_case(actor, dto)
    order = await transaction_repository.get_by_id(result.order_id)
    assert order.status == TransactionStatus.PAID
