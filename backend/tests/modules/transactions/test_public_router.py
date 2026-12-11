import datetime
import json
from datetime import timedelta, timezone
from decimal import Decimal
from typing import Any, AsyncIterator
from uuid import uuid4

import httpx
import pytest
from dishka import AsyncContainer, Provider, Scope, provide
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import AppConfig
from app.core.constants import API_V1
from app.core.db.models import RecurringConsent, RecurringPayment, Transaction
from app.core.db.uow import UnitOfWork
from app.core.enums import (
    Currency,
    Locale,
    PaymentGatewayType,
    PaymentMethodKind,
    PlanType,
    Role,
    SessionAudience,
    SubscriptionStatus,
)
from app.core.security import create_access_token, hash_password, hash_refresh_token
from app.modules.auth.dto import CreateSessionDto
from app.modules.auth.repository import SessionRepository
from app.modules.gateways import GatewayRepository
from app.modules.plans.dto import (
    CreatePlanDto,
    PlanDto,
    PlanSquadsDto,
    SetPlanDurationDto,
    UpdatePlanDto,
)
from app.modules.plans.repository import PlanRepository
from app.modules.subscriptions.dto import CreateSubscriptionDto, PlanSnapshot
from app.modules.transactions.api.schemas import CheckoutQuoteResponse
from app.modules.transactions.gateways.base import PaymentHttpClient
from app.modules.users.dto import CreateUserDto, UpdateUserDto
from app.modules.users.repository import UserRepository
from tests.fakes.container import make_test_container

_YOOKASSA_REQUESTS: list[dict[str, Any]] = []


def _yookassa_payment_created(request: httpx.Request) -> httpx.Response:
    _YOOKASSA_REQUESTS.append(json.loads(request.content))
    return httpx.Response(
        200,
        json={
            "id": f"yk-payment-router-{len(_YOOKASSA_REQUESTS)}",
            "confirmation": {"confirmation_url": "https://yookassa.ru/pay/router-1"},
        },
    )


class _PaymentHttpProvider(Provider):
    scope = Scope.APP

    @provide
    def payment_http(self) -> PaymentHttpClient:
        transport = httpx.MockTransport(_yookassa_payment_created)
        return PaymentHttpClient(httpx.AsyncClient(transport=transport))


@pytest.fixture
async def test_container(session: AsyncSession, config: AppConfig) -> AsyncIterator[AsyncContainer]:
    container = make_test_container(session, config, _PaymentHttpProvider())
    yield container
    await container.close()


@pytest.fixture
async def client(
    test_container: AsyncContainer, api_app: FastAPI
) -> AsyncIterator[httpx.AsyncClient]:
    app = api_app
    app.state.dishka_container = test_container
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as async_client:
        yield async_client


async def _auth_headers(
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> dict[str, str]:
    async with uow:
        user = await user_repository.create(
            CreateUserDto(
                login="checkoutrouter",
                password_hash=await hash_password("x", config.crypt_key.get_secret_value()),
                name="checkoutrouter",
                role=Role.USER,
                language=Locale.EN,
            )
        )
        await uow.commit()
    session = await session_repository.create(
        CreateSessionDto(
            user_id=user.id,
            refresh_token_hash=hash_refresh_token("test-refresh-token-checkout"),
            ip_address="127.0.0.1",
            user_agent=None,
            expires_at=datetime.datetime.now(timezone.utc) + timedelta(days=30),
            audience=SessionAudience.DASHBOARD,
        )
    )
    token = create_access_token(user.id, session.id, config.jwt_secret.get_secret_value())
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
async def auth_headers(
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> dict[str, str]:
    return await _auth_headers(user_repository, session_repository, uow, config)


@pytest.fixture
async def plan(plan_repository: PlanRepository) -> PlanDto:
    created = await plan_repository.create(
        CreatePlanDto(
            public_code="checkout-router-plan",
            name="Checkout Router Plan",
            type=PlanType.BOTH,
            traffic_limit=100,
            device_limit=3,
            icon_emoji_id="5429503991232900799",
            icon_emoji_fallback="⭐",
        )
    )
    await plan_repository.set_durations(
        created.id, [SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("500.00"))]
    )
    await plan_repository.update_squads(
        created.id, PlanSquadsDto(internal_squads=[uuid4()], external_squad=None)
    )
    return await plan_repository.update(UpdatePlanDto(plan_id=created.id, is_active=True))


async def test_checkout_returns_confirmation_url_for_a_valid_plan(
    client: httpx.AsyncClient,
    plan: PlanDto,
    auth_headers: dict[str, str],
    gateway_repository: GatewayRepository,
) -> None:
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA, {"shop_id": "1000", "api_key": "test_key"}
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)

    response = await client.post(
        f"{API_V1}/checkout",
        json={
            "plan_id": plan.id,
            "duration_days": 30,
            "currency": "RUB",
            "purchase_type": "NEW",
            "gateway_type": "YOOKASSA",
        },
        headers=auth_headers,
    )

    assert response.status_code == 201
    assert response.json()["confirmation_url"] == "https://yookassa.ru/pay/router-1"


async def test_customer_can_manage_only_their_own_auto_renewal(
    client,
    auth_headers,
    user_repository,
    subscription_repository,
    plan,
    session,
) -> None:
    user = await user_repository.find_by_login("checkoutrouter")
    subscription = await subscription_repository.create(
        CreateSubscriptionDto(
            user_id=user.id,
            remnawave_user_id=931110,
            status=SubscriptionStatus.ACTIVE,
            traffic_limit=100,
            device_limit=3,
            expire_at=datetime.datetime.now(timezone.utc) + timedelta(days=30),
            url="https://example.com/own-subscription",
            plan_snapshot=PlanSnapshot.from_plan(
                plan, price_paid=Decimal("500"), currency=Currency.RUB, duration_days=30
            ),
        )
    )
    url = f"{API_V1}/subscriptions/me/{subscription.id}/auto-renew"
    state = await client.get(url, headers=auth_headers)
    assert state.status_code == 200
    assert state.json()["enabled"] is False
    assert state.json()["available"] is False
    disabled = await client.put(url, json={"enabled": False}, headers=auth_headers)
    assert disabled.status_code == 200
    # no mandate to withdraw: the request changes nothing and creates no row
    assert disabled.json()["customer_disabled"] is False
    assert await session.get(RecurringPayment, subscription.id) is None
    enabled = await client.put(url, json={"enabled": True}, headers=auth_headers)
    assert enabled.status_code == 400
    other = await user_repository.create(CreateUserDto(name="another customer", telegram_id=931111))
    foreign = await subscription_repository.create(
        CreateSubscriptionDto(
            user_id=other.id,
            remnawave_user_id=931111,
            status=SubscriptionStatus.ACTIVE,
            traffic_limit=100,
            device_limit=3,
            expire_at=datetime.datetime.now(timezone.utc) + timedelta(days=30),
            url="https://example.com/foreign-subscription",
            plan_snapshot=subscription.plan_snapshot,
        )
    )
    other_url = f"{API_V1}/subscriptions/me/{foreign.id}/auto-renew"
    assert (await client.get(other_url, headers=auth_headers)).status_code == 400
    assert (
        await client.put(other_url, json={"enabled": False}, headers=auth_headers)
    ).status_code == 400


async def test_checkout_rejects_a_currency_the_gateway_does_not_settle(
    client: httpx.AsyncClient, plan: PlanDto, auth_headers: dict[str, str]
) -> None:
    response = await client.post(
        f"{API_V1}/checkout",
        json={
            "plan_id": plan.id,
            "duration_days": 30,
            "currency": "USD",
            "purchase_type": "NEW",
            "gateway_type": "YOOKASSA",
        },
        headers=auth_headers,
    )

    assert response.status_code == 400


async def test_checkout_requires_authentication(client: httpx.AsyncClient, plan: PlanDto) -> None:
    response = await client.post(
        f"{API_V1}/checkout",
        json={
            "plan_id": plan.id,
            "duration_days": 30,
            "currency": "RUB",
            "purchase_type": "NEW",
            "gateway_type": "YOOKASSA",
        },
    )

    assert response.status_code == 401


async def test_quote_returns_the_price_breakdown(
    client: httpx.AsyncClient, plan: PlanDto, auth_headers: dict[str, str]
) -> None:
    body = {"plan_id": plan.id, "duration_days": 30, "currency": "RUB"}

    response = await client.post(f"{API_V1}/checkout/quote", json=body, headers=auth_headers)

    assert response.status_code == 200
    assert set(response.json()) == {
        "base_price",
        "change_credit",
        "change_credit_days",
        "plan_discount_percent",
        "discount_percent",
        "discount_source",
        "final_price",
        "currency",
        "method_markup_percent",
        "min_amount_raise",
    }
    assert (await client.post(f"{API_V1}/checkout/quote", json=body)).status_code == 401


async def test_quote_for_a_method_folds_its_markup_into_the_list_price(
    client: httpx.AsyncClient,
    plan: PlanDto,
    auth_headers: dict[str, str],
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
) -> None:
    async with uow:
        await gateway_repository.set_markup(PaymentGatewayType.YOOKASSA, None, Decimal("10"))
    body = {"plan_id": plan.id, "duration_days": 30, "currency": "RUB"}

    plain = (await client.post(f"{API_V1}/checkout/quote", json=body, headers=auth_headers)).json()
    marked = (
        await client.post(
            f"{API_V1}/checkout/quote",
            json={**body, "gateway_type": "YOOKASSA"},
            headers=auth_headers,
        )
    ).json()

    assert Decimal(marked["final_price"]) > Decimal(plain["final_price"])
    assert Decimal(marked["base_price"]) > Decimal(plain["base_price"])
    assert marked["discount_percent"] == plain["discount_percent"] == 0
    assert Decimal(plain["method_markup_percent"]) == 0
    assert Decimal(marked["method_markup_percent"]) == 10


async def _customer_headers(
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
    name: str,
    audience: SessionAudience,
    telegram_mini_app: bool = False,
    personal_discount: int = 0,
) -> dict[str, str]:
    async with uow:
        user = await user_repository.create(CreateUserDto(name=name, language=Locale.EN))
        await user_repository.update_fields(
            user.id, UpdateUserDto(personal_discount=personal_discount)
        )
        await uow.commit()
    session = await session_repository.create(
        CreateSessionDto(
            user_id=user.id,
            refresh_token_hash=hash_refresh_token(f"txn-{name}"),
            ip_address="127.0.0.1",
            user_agent=None,
            expires_at=datetime.datetime.now(timezone.utc) + timedelta(days=30),
            audience=audience,
            telegram_mini_app=telegram_mini_app,
        )
    )
    token = create_access_token(user.id, session.id, config.jwt_secret.get_secret_value())
    return {"Authorization": f"Bearer {token}"}


async def _enable_yookassa(gateway_repository: GatewayRepository) -> None:
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA, {"shop_id": "1000", "api_key": "test_key"}
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)


def _checkout_body(plan: PlanDto) -> dict[str, object]:
    return {
        "plan_id": plan.id,
        "duration_days": 30,
        "currency": "RUB",
        "purchase_type": "NEW",
        "gateway_type": "YOOKASSA",
    }


async def test_a_cabinet_checkout_returns_to_the_cabinet(
    client: httpx.AsyncClient,
    plan: PlanDto,
    gateway_repository: GatewayRepository,
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.cabinet, "domain", "cabinet.example.com")
    await _enable_yookassa(gateway_repository)
    cabinet = await _customer_headers(
        user_repository, session_repository, uow, config, "cab-buyer", SessionAudience.CABINET
    )
    _YOOKASSA_REQUESTS.clear()

    response = await client.post(f"{API_V1}/checkout", json=_checkout_body(plan), headers=cabinet)

    assert response.status_code == 201
    order_id = response.json()["order_id"]
    assert _YOOKASSA_REQUESTS[-1]["confirmation"]["return_url"] == (
        f"https://cabinet.example.com/payment/result?order_id={order_id}"
    )


async def test_a_mini_app_session_pays_only_by_what_telegram_allows(
    client: httpx.AsyncClient,
    plan: PlanDto,
    gateway_repository: GatewayRepository,
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> None:
    await _enable_yookassa(gateway_repository)
    mini_app = await _customer_headers(
        user_repository,
        session_repository,
        uow,
        config,
        "mini-app-buyer",
        SessionAudience.CABINET,
        telegram_mini_app=True,
    )

    methods = await client.get(f"{API_V1}/checkout/methods", headers=mini_app)
    assert methods.json()["items"] == []
    response = await client.post(f"{API_V1}/checkout", json=_checkout_body(plan), headers=mini_app)
    assert response.status_code == 400
    assert response.json()["code"] == "GATEWAY_NOT_AVAILABLE"


async def test_a_free_order_needs_no_gateway_and_lists_without_one(
    client: httpx.AsyncClient,
    plan: PlanDto,
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> None:
    buyer = await _customer_headers(
        user_repository,
        session_repository,
        uow,
        config,
        "free-buyer",
        SessionAudience.CABINET,
        personal_discount=100,
    )
    body = {k: v for k, v in _checkout_body(plan).items() if k != "gateway_type"}

    created = await client.post(f"{API_V1}/checkout", json=body, headers=buyer)
    assert created.status_code == 201, created.json()
    assert created.json()["confirmation_url"] is None

    listed = await client.get(f"{API_V1}/transactions/me", headers=buyer)
    assert [item["gateway_type"] for item in listed.json()["items"]] == [None]


async def test_a_dashboard_checkout_keeps_the_old_return_address(
    client: httpx.AsyncClient,
    plan: PlanDto,
    gateway_repository: GatewayRepository,
    auth_headers: dict[str, str],
    config: AppConfig,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(config.cabinet, "domain", "cabinet.example.com")
    await _enable_yookassa(gateway_repository)
    _YOOKASSA_REQUESTS.clear()

    response = await client.post(
        f"{API_V1}/checkout", json=_checkout_body(plan), headers=auth_headers
    )

    assert response.status_code == 201
    assert _YOOKASSA_REQUESTS[-1]["confirmation"]["return_url"] == (
        f"https://{config.domain.get_secret_value()}"
    )


async def test_own_transactions_list_and_detail(
    client: httpx.AsyncClient,
    plan: PlanDto,
    plan_repository: PlanRepository,
    gateway_repository: GatewayRepository,
    user_repository: UserRepository,
    session_repository: SessionRepository,
    uow: UnitOfWork,
    config: AppConfig,
) -> None:
    await _enable_yookassa(gateway_repository)
    mine = await _customer_headers(
        user_repository, session_repository, uow, config, "txn-mine", SessionAudience.CABINET
    )
    theirs = await _customer_headers(
        user_repository, session_repository, uow, config, "txn-theirs", SessionAudience.CABINET
    )
    own_order = (
        await client.post(f"{API_V1}/checkout", json=_checkout_body(plan), headers=mine)
    ).json()["order_id"]
    foreign_order = (
        await client.post(f"{API_V1}/checkout", json=_checkout_body(plan), headers=theirs)
    ).json()["order_id"]

    listed = await client.get(f"{API_V1}/transactions/me", headers=mine)
    assert listed.status_code == 200
    assert [item["id"] for item in listed.json()["items"]] == [own_order]
    assert listed.json()["items"][0]["plan_name"] == plan.name
    assert listed.json()["items"][0]["plan_icon_emoji_id"] == "5429503991232900799"
    assert listed.json()["items"][0]["plan_icon_emoji_fallback"] == "⭐"
    # "try again" reopens the same plan; a new purchase targets no subscription
    assert listed.json()["items"][0]["plan_id"] == plan.id
    assert listed.json()["items"][0]["target_subscription_id"] is None
    # no discount on this order: the base price is the final one
    item = listed.json()["items"][0]
    assert item["base_price"] == item["final_price"]
    assert (item["plan_discount_percent"], item["discount_percent"]) == (0, 0)
    assert item["discount_source"] == "NONE"

    # a plan renamed after the purchase reads the same in the history as in the catalog
    await plan_repository.update(UpdatePlanDto(plan_id=plan.id, name="Renamed"))
    detail = await client.get(f"{API_V1}/transactions/me/{own_order}", headers=mine)
    assert detail.status_code == 200
    assert detail.json()["plan_name"] == "Renamed"
    foreign = await client.get(f"{API_V1}/transactions/me/{foreign_order}", headers=mine)
    assert foreign.status_code == 404
    assert foreign.json()["code"] == "PAYMENT_ORDER_NOT_FOUND"

    assert (await client.get(f"{API_V1}/checkout/methods", headers=mine)).status_code == 200


@pytest.mark.parametrize("prechecked", [False, True])
async def test_checkout_records_the_exact_terms_the_customer_accepted(
    client,
    plan,
    auth_headers,
    gateway_repository,
    session,
    prechecked,
):
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA,
        {
            "shop_id": "1000",
            "api_key": "test_key",
            "payment_mode": "both",
            "recurring_consent_prechecked": str(prechecked).lower(),
        },
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    payload = {
        "plan_id": plan.id,
        "duration_days": 30,
        "currency": "RUB",
        "purchase_type": "NEW",
        "gateway_type": "YOOKASSA",
    }
    response = await client.post(
        f"{API_V1}/checkout/recurring-terms", json=payload, headers=auth_headers
    )
    assert response.status_code == 200
    terms = response.json()["terms"]
    assert terms["text"] and terms["amount_limit"] == "500"
    payload.update(recurring_consent=True, recurring_terms_id=terms["terms_id"])
    response = await client.post(f"{API_V1}/checkout", json=payload, headers=auth_headers)
    assert response.status_code == 201
    order = await session.get(Transaction, response.json()["order_id"])
    recorded = await session.get(RecurringConsent, order.recurring_consent_id)
    # the payment method's markup is kept for the renewals, never shown to the customer
    hidden = {"method_markup_percent", "gateway_min_amount"}
    assert not hidden & terms.keys()
    assert {k: v for k, v in recorded.terms.items() if k not in hidden} == terms
    assert recorded.user_id == order.user_id
    assert recorded.accepted_at is not None and recorded.revoked_at is None
    assert recorded.ip_address == "127.0.0.1"
    # a box the shop started ticked is told apart from one the customer ticked
    assert recorded.prechecked is prechecked


async def test_renewal_terms_carry_the_gateway_minimum_into_the_consent(
    client,
    plan,
    auth_headers,
    gateway_repository,
    session,
):
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA,
        {"shop_id": "1000", "api_key": "test_key", "payment_mode": "both"},
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    await gateway_repository.update_settings(PaymentGatewayType.YOOKASSA, {"min_amount": "600"})
    payload = {
        "plan_id": plan.id,
        "duration_days": 30,
        "currency": "RUB",
        "purchase_type": "NEW",
        "gateway_type": "YOOKASSA",
    }
    terms = (
        await client.post(f"{API_V1}/checkout/recurring-terms", json=payload, headers=auth_headers)
    ).json()["terms"]
    assert (terms["initial_amount"], terms["amount_limit"]) == ("600", "600")

    response = await client.post(
        f"{API_V1}/checkout",
        headers=auth_headers,
        json={
            **payload,
            "expected_price": terms["initial_amount"],
            "recurring_consent": True,
            "recurring_terms_id": terms["terms_id"],
        },
    )

    assert response.status_code == 201
    order = await session.get(Transaction, response.json()["order_id"])
    assert order.final_price == Decimal("600")
    recorded = await session.get(RecurringConsent, order.recurring_consent_id)
    assert recorded.terms["terms_id"] == terms["terms_id"]
    assert recorded.terms["gateway_min_amount"] == "600"


async def test_renewal_terms_carry_the_markup_of_the_chosen_payment_method(
    client, plan, auth_headers, gateway_repository
):
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA,
        {
            "shop_id": "1000",
            "api_key": "test_key",
            "payment_mode": "both",
            "payment_methods": "BANK_CARD,YOO_MONEY",
        },
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    await gateway_repository.set_markup(
        PaymentGatewayType.YOOKASSA, PaymentMethodKind.YOO_MONEY, Decimal("10")
    )
    payload = {
        "plan_id": plan.id,
        "duration_days": 30,
        "currency": "RUB",
        "purchase_type": "NEW",
        "gateway_type": "YOOKASSA",
        "payment_method": "YOO_MONEY",
    }
    response = await client.post(
        f"{API_V1}/checkout/recurring-terms", json=payload, headers=auth_headers
    )
    terms = response.json()["terms"]
    assert Decimal(terms["amount_limit"]) > 500
    payload.update(recurring_consent=True, recurring_terms_id=terms["terms_id"])
    response = await client.post(f"{API_V1}/checkout", json=payload, headers=auth_headers)
    assert response.status_code == 201


@pytest.mark.parametrize("terms_id", [None, "0" * 64])
async def test_checkout_rejects_unconfirmed_or_changed_renewal_terms(
    client,
    plan,
    auth_headers,
    gateway_repository,
    terms_id,
):
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA,
        {"shop_id": "1000", "api_key": "test_key", "payment_mode": "both"},
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    before = len(_YOOKASSA_REQUESTS)
    response = await client.post(
        f"{API_V1}/checkout",
        headers=auth_headers,
        json={
            "plan_id": plan.id,
            "duration_days": 30,
            "currency": "RUB",
            "purchase_type": "NEW",
            "gateway_type": "YOOKASSA",
            "recurring_consent": True,
            "recurring_terms_id": terms_id,
        },
    )
    assert response.status_code == 409
    assert len(_YOOKASSA_REQUESTS) == before


async def test_replacing_a_recurring_checkout_revokes_its_authorization(
    client,
    plan,
    auth_headers,
    gateway_repository,
    session,
):
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA,
        {"shop_id": "1000", "api_key": "test_key", "payment_mode": "both"},
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    payload = {
        "plan_id": plan.id,
        "duration_days": 30,
        "currency": "RUB",
        "purchase_type": "NEW",
        "gateway_type": "YOOKASSA",
    }
    terms = (
        await client.post(f"{API_V1}/checkout/recurring-terms", json=payload, headers=auth_headers)
    ).json()["terms"]
    first = await client.post(
        f"{API_V1}/checkout",
        headers=auth_headers,
        json={**payload, "recurring_consent": True, "recurring_terms_id": terms["terms_id"]},
    )
    assert first.status_code == 201
    old_order = await session.get(Transaction, first.json()["order_id"])
    second = await client.post(
        f"{API_V1}/checkout",
        headers=auth_headers,
        json={**payload, "replaces_order_id": old_order.id},
    )
    assert second.status_code == 201
    consent = await session.get(
        RecurringConsent, old_order.recurring_consent_id, populate_existing=True
    )
    assert consent.revoked_at is not None
    fresh = await session.get(Transaction, second.json()["order_id"])
    assert fresh.recurring_consent_id is None


@pytest.mark.parametrize(
    ("mode", "consent", "expected"),
    [
        ("single", False, 201),
        ("single", True, 409),
        ("both", False, 201),
        ("both", True, 201),
        ("recurring", False, 400),
        ("recurring", True, 201),
    ],
)
async def test_yookassa_payment_mode_enforces_checkout_consent(
    client,
    plan,
    auth_headers,
    gateway_repository,
    mode,
    consent,
    expected,
):
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA,
        {"shop_id": "1000", "api_key": "test_key", "payment_mode": mode},
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)
    payload = {
        "plan_id": plan.id,
        "duration_days": 30,
        "currency": "RUB",
        "purchase_type": "NEW",
        "gateway_type": "YOOKASSA",
    }
    response = await client.post(
        f"{API_V1}/checkout/recurring-terms", json=payload, headers=auth_headers
    )
    assert response.status_code == 200
    terms = response.json()["terms"]
    assert (terms is not None) == (mode != "single")
    methods = (await client.get(f"{API_V1}/checkout/methods", headers=auth_headers)).json()["items"]
    method = next(item for item in methods if item["gateway_type"] == "YOOKASSA")
    assert method["recurring_required"] == (mode == "recurring")
    count = len(_YOOKASSA_REQUESTS)
    response = await client.post(
        f"{API_V1}/checkout",
        headers=auth_headers,
        json={
            **payload,
            "recurring_consent": consent,
            "recurring_terms_id": terms["terms_id"] if terms else "0" * 64,
        },
    )
    assert response.status_code == expected
    if expected == 201:
        assert _YOOKASSA_REQUESTS[-1]["save_payment_method"] is consent
    else:
        assert len(_YOOKASSA_REQUESTS) == count


@pytest.mark.parametrize(
    ("query", "methods"), [("?split_methods=true", ["SBP", None]), ("", [None])]
)
async def test_checkout_methods_split_yookassa_only_when_asked(
    query, methods, client, auth_headers, gateway_repository
):
    await gateway_repository.update_settings(
        PaymentGatewayType.YOOKASSA,
        {"shop_id": "1000", "api_key": "test_key", "payment_methods": "SBP,ALL"},
    )
    await gateway_repository.set_active(PaymentGatewayType.YOOKASSA, True)

    response = await client.get(f"{API_V1}/checkout/methods{query}", headers=auth_headers)

    items = [i for i in response.json()["items"] if i["gateway_type"] == "YOOKASSA"]
    assert [i["method"] for i in items] == methods


def test_quote_response_hides_the_customers_own_markup() -> None:
    # the payment method's markup is shown beside the method; a per-customer one never
    assert [n for n in CheckoutQuoteResponse.model_fields if "markup" in n] == [
        "method_markup_percent"
    ]
