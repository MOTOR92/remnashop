from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from remnapy import RemnawaveSDK

from app.core.config import AppConfig
from app.core.db.uow import UnitOfWork
from app.core.enums import (
    Currency,
    DiscountSource,
    PaymentGatewayType,
    PaymentMethodKind,
    PlanAvailability,
    PlanType,
    TransactionStatus,
)
from app.core.error_codes import ErrorCode
from app.core.exceptions import ConflictError, NotFoundError, ValidationError
from app.core.ports import EventPublisher
from app.core.utils.time import datetime_now
from app.modules.gateways.repository import GatewayRepository
from app.modules.legal import LegalAcceptanceRecorder
from app.modules.legal.repository import LegalRepository
from app.modules.plans.constructor import (
    ConstructorCatalogDto,
    ConstructorOptionDto,
    ConstructorSettingsDto,
    ConstructorVariantDto,
    project_constructor_catalog,
)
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
from app.modules.promocodes.repository import PromocodeRepository
from app.modules.settings import GetAccessSettingsUseCase
from app.modules.settings.dto import UpdateShopSettingsDto
from app.modules.settings.repository import SettingsRepository
from app.modules.subscriptions import SubscriptionRepository
from app.modules.transactions.checkout_pricing import CheckoutPricer
from app.modules.transactions.dto import QuoteCheckoutDto
from app.modules.transactions.fulfillment import settle_verified_payment
from app.modules.transactions.gateways.base import ProviderPayment
from app.modules.transactions.repository import TransactionRepository
from app.modules.transactions.usecases import CreateCheckoutUseCase, QuoteCheckoutUseCase
from app.modules.transactions.waitlist_repository import WaitlistRepository
from app.modules.translations import TranslationRepository
from app.modules.users import UserRepository
from app.modules.users.dto import CreateUserDto, UpdateUserDto, UserDto
from tests.fakes.dispatch import RecordingDispatch
from tests.fakes.events import RecordingEventPublisher
from tests.fakes.payment_texts import FixedPaymentTexts
from tests.fakes.recurring import make_recurring_checkout
from tests.fakes.remnawave import FakeUserStore, _user_payload
from tests.modules.subscriptions.factories import make_change_credit_calculator, make_eligibility
from tests.modules.transactions.test_repository import _order_dto
from tests.modules.transactions.test_usecases import (
    _checkout_dto,
    _FakeFactory,
    _FakeGateway,
    _make_unlimited,
    _promocode,
    _seed_subscription,
    _unlimited_plan,
)


@pytest.fixture
def pricer(
    plan_repository: PlanRepository,
    user_repository: UserRepository,
    pricing_repository: PricingRepository,
    promocode_repository: PromocodeRepository,
    uow: UnitOfWork,
    remnawave_sdk: RemnawaveSDK,
) -> CheckoutPricer:
    return CheckoutPricer(
        plan_repository,
        user_repository,
        make_eligibility(plan_repository.session),
        pricing_repository,
        uow,
        PromocodeLivenessCheck(promocode_repository),
        SubscriptionRepository(plan_repository.session),
        SettingsRepository(plan_repository.session),
        make_change_credit_calculator(plan_repository.session, remnawave_sdk),
        GatewayRepository(plan_repository.session),
        TransactionRepository(plan_repository.session),
    )


@pytest.fixture
def quote_use_case(
    pricer: CheckoutPricer,
    uow: UnitOfWork,
    plan_repository: PlanRepository,
    remnawave_sdk: RemnawaveSDK,
) -> QuoteCheckoutUseCase:
    session = plan_repository.session
    return QuoteCheckoutUseCase(
        pricer,
        uow,
        SubscriptionRepository(session),
        make_change_credit_calculator(session, remnawave_sdk),
    )


@pytest.fixture
def checkout_use_case(
    pricer: CheckoutPricer,
    plan_repository: PlanRepository,
    user_repository: UserRepository,
    gateway_repository: GatewayRepository,
    transaction_repository: TransactionRepository,
    subscription_repository: SubscriptionRepository,
    settings_repository: SettingsRepository,
    waitlist_repository: WaitlistRepository,
    uow: UnitOfWork,
    config: AppConfig,
    event_publisher: EventPublisher,
    legal_repository: LegalRepository,
    translation_repository: TranslationRepository,
) -> CreateCheckoutUseCase:
    return CreateCheckoutUseCase(
        pricer,
        user_repository,
        gateway_repository,
        transaction_repository,
        subscription_repository,
        make_eligibility(plan_repository.session),
        uow,
        _FakeFactory(_FakeGateway()),
        RecordingDispatch(),
        GetAccessSettingsUseCase(settings_repository, uow),
        waitlist_repository,
        settings_repository,
        config,
        event_publisher,
        LegalAcceptanceRecorder(legal_repository, translation_repository),
        FixedPaymentTexts(),
        make_recurring_checkout(plan_repository.session),
    )


@pytest.fixture
async def actor(user_repository: UserRepository) -> UserDto:
    return await user_repository.create(CreateUserDto(name="quote-buyer", telegram_id=700_101))


@pytest.fixture
async def plan(plan_repository: PlanRepository) -> PlanDto:
    created = await plan_repository.create(
        CreatePlanDto(
            public_code="quote-test-plan",
            name="Quote Test Plan",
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


@pytest.fixture
async def _active_yookassa(gateway_repository: GatewayRepository, uow: UnitOfWork) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA, {"shop_id": "1", "api_key": "k"}
        )
        await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)


def _quote_dto(plan: PlanDto) -> QuoteCheckoutDto:
    return QuoteCheckoutDto(plan_id=plan.id, duration_days=30, currency=Currency.RUB)


async def _set(
    user_repository: UserRepository, uow: UnitOfWork, actor: UserDto, fields: UpdateUserDto
) -> UserDto:
    async with uow:
        await user_repository.update_fields(actor.id, fields)
    user = await user_repository.find_by_id(actor.id)
    assert user is not None
    return user


async def test_quote_matches_the_checkout_price(
    quote_use_case: QuoteCheckoutUseCase,
    checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    buyer = await _set(user_repository, uow, actor, UpdateUserDto(personal_discount=10))

    quote = await quote_use_case(buyer, _quote_dto(plan))
    result = await checkout_use_case(buyer, _checkout_dto(buyer, plan))

    order = await transaction_repository.get_by_id(result.order_id)
    assert quote.final_price == order.final_price
    assert quote.discount_source is DiscountSource.PERSONAL


async def test_quote_ignores_a_discount_from_an_ended_promocode(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    promocode_repository: PromocodeRepository,
    uow: UnitOfWork,
) -> None:
    dead = await _promocode(promocode_repository, "QUOTEDEAD", live=False)
    buyer = await _set(
        user_repository,
        uow,
        actor,
        UpdateUserDto(purchase_discount=20, purchase_discount_promocode_id=dead),
    )

    quote = await quote_use_case(buyer, _quote_dto(plan))

    assert quote.discount_percent == 0


async def test_quote_refuses_a_hidden_plan_like_a_missing_one(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
) -> None:
    await plan_repository.update_access(
        plan.id,
        PlanAccessDto(
            availability=PlanAvailability.LINK, allowed_telegram_ids=[], allowed_emails=[]
        ),
    )

    with pytest.raises(NotFoundError) as error:
        await quote_use_case(actor, _quote_dto(plan))

    assert error.value.code is ErrorCode.PLAN_NOT_FOUND


async def test_quote_does_not_spend_the_purchase_discount(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    user_repository: UserRepository,
    uow: UnitOfWork,
) -> None:
    buyer = await _set(user_repository, uow, actor, UpdateUserDto(purchase_discount=20))

    quote = await quote_use_case(buyer, _quote_dto(plan))

    assert quote.discount_source is DiscountSource.PURCHASE
    user = await user_repository.find_by_id(actor.id)
    assert user is not None and user.purchase_discount == 20


async def test_checkout_refuses_a_total_the_customer_was_not_shown(
    quote_use_case: QuoteCheckoutUseCase,
    checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    transaction_repository: TransactionRepository,
) -> None:
    quote = await quote_use_case(actor, _quote_dto(plan))
    stale = replace(_checkout_dto(actor, plan), expected_price=quote.final_price + 1)

    with pytest.raises(ConflictError) as error:
        await checkout_use_case(actor, stale)

    assert error.value.code is ErrorCode.PRICE_CHANGED
    assert await transaction_repository.count_open_new_orders(actor.id, datetime_now()) == 0

    shown = replace(_checkout_dto(actor, plan), expected_price=quote.final_price)
    result = await checkout_use_case(actor, shown)
    order = await transaction_repository.get_by_id(result.order_id)
    assert order.final_price == quote.final_price


async def test_quote_refuses_a_change_to_the_same_plan(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_309, plan_id=plan.id
    )

    with pytest.raises(ValidationError) as error:
        await quote_use_case(
            actor,
            QuoteCheckoutDto(
                plan_id=plan.id,
                duration_days=30,
                currency=Currency.RUB,
                change_subscription_id=subscription_id,
            ),
        )

    assert error.value.code is ErrorCode.CHANGE_SAME_PLAN


async def test_quote_of_a_change_between_unlimited_plans_shows_the_credit(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_301, plan_id=plan.id
    )
    await _make_unlimited(subscription_repository, subscription_id)
    premium = await _unlimited_plan(plan_repository, "quote-premium-forever", "5000")

    quote = await quote_use_case(
        actor,
        QuoteCheckoutDto(
            plan_id=premium.id,
            duration_days=0,
            currency=Currency.RUB,
            change_subscription_id=subscription_id,
        ),
    )

    assert quote.change_credit == Decimal("500.00")
    assert quote.final_price == Decimal("4500")


async def test_quote_of_an_unlimited_change_with_credit_off_is_the_full_price(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
) -> None:
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_302, plan_id=plan.id
    )
    await _make_unlimited(subscription_repository, subscription_id)
    premium = await _unlimited_plan(plan_repository, "quote-premium-nocredit", "5000")
    await SettingsRepository(plan_repository.session).update_shop_settings(
        UpdateShopSettingsDto(
            plan_change_credit_enabled=False,
            fields_set=frozenset({"plan_change_credit_enabled"}),
        )
    )

    quote = await quote_use_case(
        actor,
        QuoteCheckoutDto(
            plan_id=premium.id,
            duration_days=0,
            currency=Currency.RUB,
            change_subscription_id=subscription_id,
        ),
    )

    assert quote.change_credit == Decimal("0")
    assert quote.final_price == Decimal("5000")


@pytest.mark.parametrize(("credit_enabled", "expected"), [(True, (29, 30)), (False, (0,))])
async def test_quote_of_a_fixed_term_change_shows_the_credit_days(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    subscription_repository: SubscriptionRepository,
    remnawave_store: FakeUserStore,
    credit_enabled: bool,
    expected: tuple[int, ...],
) -> None:
    # 500 paid for 30 days on another plan, about 30 left: a 500/30 plan gives about 30 days
    subscription_id = await _seed_subscription(
        subscription_repository, user_id=actor.id, remnawave_user_id=820_303, plan_id=plan.id + 1
    )
    remnawave_store[820_303] = _user_payload(
        user_id=820_303, username="quote-days", expire_at=datetime_now() + timedelta(days=30)
    )
    await SettingsRepository(plan_repository.session).update_shop_settings(
        UpdateShopSettingsDto(
            plan_change_credit_enabled=credit_enabled,
            fields_set=frozenset({"plan_change_credit_enabled"}),
        )
    )

    quote = await quote_use_case(
        actor,
        QuoteCheckoutDto(
            plan_id=plan.id,
            duration_days=30,
            currency=Currency.RUB,
            change_subscription_id=subscription_id,
        ),
    )

    assert quote.change_credit_days in expected
    assert quote.final_price == Decimal("500.00")


async def test_quote_with_method_includes_markup(
    quote_use_case: QuoteCheckoutUseCase,
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    actor: UserDto,
    plan: PlanDto,
) -> None:
    async with uow:
        await gateway_repository.set_markup(
            PaymentGatewayType.YOOKASSA, PaymentMethodKind.BANK_CARD, Decimal("3.5")
        )
    data = QuoteCheckoutDto(plan_id=plan.id, duration_days=30, currency=Currency.RUB)

    plain = await quote_use_case(actor, data)
    card = await quote_use_case(
        actor,
        replace(
            data,
            gateway_type=PaymentGatewayType.YOOKASSA,
            payment_method=PaymentMethodKind.BANK_CARD,
        ),
    )
    sbp = await quote_use_case(
        actor,
        replace(
            data, gateway_type=PaymentGatewayType.YOOKASSA, payment_method=PaymentMethodKind.SBP
        ),
    )

    assert plain.method_markup_percent == 0
    assert sbp.final_price == plain.final_price
    assert card.final_price > plain.final_price
    assert card.plan_price == plain.final_price
    assert (
        card.method_base_price - card.method_change_credit > plain.base_price - plain.change_credit
    )


async def test_quote_drops_the_plan_discount_after_the_limit(
    quote_use_case: QuoteCheckoutUseCase,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    transaction_repository: TransactionRepository,
    uow: UnitOfWork,
) -> None:
    async with uow:
        await plan_repository.update_discount(
            UpdatePlanDiscountDto(
                plan_id=plan.id,
                discount_percent=30,
                discount_starts_at=None,
                discount_ends_at=None,
                discount_purchase_limit=1,
            )
        )
    assert (await quote_use_case(actor, _quote_dto(plan))).plan_discount_percent == 30

    async with uow:
        bought = await transaction_repository.create(
            replace(
                _order_dto(user_id=actor.id, plan_id=plan.id, idempotency_key="limit-used"),
                plan_discount_percent=30,
            )
        )
    await transaction_repository.mark_status(bought.id, TransactionStatus.PAID)
    assert (await quote_use_case(actor, _quote_dto(plan))).plan_discount_percent == 0

    await transaction_repository.mark_status(bought.id, TransactionStatus.REFUNDED)
    assert (await quote_use_case(actor, _quote_dto(plan))).plan_discount_percent == 30


async def test_constructor_variant_uses_native_frozen_checkout(
    quote_use_case: QuoteCheckoutUseCase,
    checkout_use_case: CreateCheckoutUseCase,
    _active_yookassa: None,
    actor: UserDto,
    plan: PlanDto,
    plan_repository: PlanRepository,
    transaction_repository: TransactionRepository,
    user_repository: UserRepository,
    uow: UnitOfWork,
) -> None:
    config = ConstructorSettingsDto(
        enabled=True,
        catalog=ConstructorCatalogDto(
            version=1,
            options=[ConstructorOptionDto(id="extra", label="Extra access")],
            variants=[ConstructorVariantDto(plan_id=plan.id, option_ids=["extra"])],
        ),
    )
    async with uow:
        await plan_repository.set_constructor_settings(config)
    public = project_constructor_catalog(await plan_repository.get_constructor_settings(), [plan])
    assert public is not None
    variant_id = public.variants[0].plan_id
    quote = await quote_use_case(
        actor, QuoteCheckoutDto(plan_id=variant_id, duration_days=30, currency=Currency.RUB)
    )
    request = replace(_checkout_dto(actor, plan), expected_price=quote.final_price)
    result = await checkout_use_case(actor, request)
    order = await transaction_repository.get_by_id(result.order_id)
    assert order.final_price == quote.final_price
    assert order.plan_snapshot.plan_id == variant_id
    assert order.plan_snapshot.traffic_limit == plan.traffic_limit
    assert order.plan_snapshot.device_limit == plan.device_limit
    async with uow:
        await plan_repository.set_constructor_settings(config.model_copy(update={"enabled": False}))
        await plan_repository.set_durations(
            plan.id,
            [SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("1000.00"))],
        )
    changed = await quote_use_case(actor, _quote_dto(plan))
    assert changed.final_price != quote.final_price
    frozen = await transaction_repository.get_by_id(result.order_id)
    assert frozen.final_price == quote.final_price
    assert frozen.plan_snapshot == order.plan_snapshot

    # Simulate the verified provider response after the shop has changed its price.
    payment = ProviderPayment(
        paid=True,
        amount=quote.final_price,
        reference=frozen.idempotency_key,
        currency=Currency.RUB.value,
        provider_payment_id="constructor-confirmed",
    )
    dispatch = RecordingDispatch()
    events = RecordingEventPublisher()
    for expected in (True, False):
        assert (
            await settle_verified_payment(
                frozen,
                payment,
                transaction_repository=transaction_repository,
                user_repository=user_repository,
                event_publisher=events,
                uow=uow,
                dispatch=dispatch,
            )
            is expected
        )
    paid = await transaction_repository.get_by_id(order.id)
    assert paid.status is TransactionStatus.PAID
    assert paid.final_price == quote.final_price
    assert paid.plan_snapshot == order.plan_snapshot
    assert len(dispatch.messages) == 1
    assert Decimal(dispatch.messages[0]["price_paid"]) == quote.final_price
    assert dispatch.messages[0]["plan_snapshot"] == order.plan_snapshot.to_json()
