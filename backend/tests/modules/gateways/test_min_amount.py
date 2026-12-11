from decimal import Decimal
from typing import Optional

import pytest

from app.core.db.uow import UnitOfWork
from app.core.enums import Currency, Locale, PaymentGatewayType, Role
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.gateways.dto import UpdateGatewaySettingsDto
from app.modules.gateways.events import GatewayChangedEvent
from app.modules.gateways.field_catalog import GATEWAY_FIELD_CATALOG, GatewayFieldKind
from app.modules.gateways.gateway_settings import DEFAULT_MIN_AMOUNTS, gateway_min_amount
from app.modules.gateways.repository import GatewayRepository
from app.modules.gateways.usecases import UpdateGatewaySettingsUseCase
from app.modules.pricing import PricingRepository
from app.modules.transactions.gateways.registry import RegistryGatewayCurrencies
from app.modules.users.dto import UserDto
from tests.fakes.events import RecordingEventPublisher

OWNER = UserDto(login="admin", name="admin", role=Role.OWNER, language=Locale.EN)
# RUB, whole units
RUB_GATEWAY = PaymentGatewayType.RIOPAY
# USD, two decimals
USD_GATEWAY = PaymentGatewayType.CRYPTOMUS


def _update(
    repo: GatewayRepository, uow: UnitOfWork, publisher: RecordingEventPublisher
) -> UpdateGatewaySettingsUseCase:
    return UpdateGatewaySettingsUseCase(
        repo,
        publisher,  # type: ignore[arg-type]
        uow,
        RegistryGatewayCurrencies(),
        PricingRepository(repo.session),
    )


def test_every_gateway_has_an_optional_min_amount_field() -> None:
    for fields in GATEWAY_FIELD_CATALOG.values():
        (spec,) = [field for field in fields if field.key == "min_amount"]
        assert spec.kind is GatewayFieldKind.AMOUNT
        assert not spec.required


def test_every_currency_has_a_default_minimum() -> None:
    # a currency without one would fail the gateway list and every checkout in it
    assert set(DEFAULT_MIN_AMOUNTS) == set(Currency)


@pytest.mark.parametrize(
    ("values", "currency", "expected"),
    [
        ({}, Currency.RUB, Decimal(1)),
        ({}, Currency.XTR, Decimal(1)),
        ({}, Currency.USD, Decimal("0.1")),
        ({"min_amount": " "}, Currency.USD, Decimal("0.1")),
        ({"min_amount": "150"}, Currency.RUB, Decimal(150)),
        ({"min_amount": "NaN"}, Currency.RUB, Decimal(1)),
        ({"min_amount": "Infinity"}, Currency.USD, Decimal("0.1")),
        ({"min_amount": "-5"}, Currency.RUB, Decimal(1)),
    ],
)
def test_gateway_min_amount_falls_back_to_the_currency_default(
    values: dict[str, str], currency: Currency, expected: Decimal
) -> None:
    assert gateway_min_amount(values, currency) == expected


@pytest.mark.parametrize(
    ("gateway_type", "amount", "accepted"),
    [
        (RUB_GATEWAY, "1", True),
        (RUB_GATEWAY, "9999", True),
        (RUB_GATEWAY, "0", False),
        (RUB_GATEWAY, "1.5", False),
        (RUB_GATEWAY, "10000", False),
        (RUB_GATEWAY, "abc", False),
        (RUB_GATEWAY, "NaN", False),
        (RUB_GATEWAY, "100.00", True),
        (RUB_GATEWAY, "1e2", False),
        (RUB_GATEWAY, "+5", False),
        (USD_GATEWAY, "0.1", True),
        (USD_GATEWAY, "10.55", True),
        (USD_GATEWAY, "0.05", False),
        (USD_GATEWAY, "1.005", False),
        (USD_GATEWAY, "10000", False),
    ],
)
async def test_min_amount_range_follows_the_currency_rounding(
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    gateway_type: PaymentGatewayType,
    amount: str,
    accepted: bool,
) -> None:
    update = _update(gateway_repository, uow, RecordingEventPublisher())
    data = UpdateGatewaySettingsDto(type=gateway_type, values={"min_amount": amount})

    if accepted:
        gateway = await update(OWNER, data)
        assert gateway.values["min_amount"] == amount
        return
    with pytest.raises(ValidationError) as exc:
        await update(OWNER, data)
    assert exc.value.code is ErrorCode.GATEWAY_MIN_AMOUNT_INVALID


@pytest.mark.parametrize(
    ("values", "kept"),
    [
        ({"currency": "USD"}, None),
        ({"currency": "RUB"}, "100"),
        ({"service_id": "1"}, "100"),
        ({"currency": "USD", "min_amount": "5.50"}, "5.50"),
    ],
)
async def test_currency_change_clears_the_minimum(
    gateway_repository: GatewayRepository,
    uow: UnitOfWork,
    values: dict[str, str],
    kept: Optional[str],
) -> None:
    publisher = RecordingEventPublisher()
    update = _update(gateway_repository, uow, publisher)
    await update(OWNER, UpdateGatewaySettingsDto(type=RUB_GATEWAY, values={"min_amount": "100"}))

    gateway = await update(OWNER, UpdateGatewaySettingsDto(type=RUB_GATEWAY, values=values))

    assert gateway.values.get("min_amount") == kept
    event = publisher.events[-1]
    assert isinstance(event, GatewayChangedEvent)
    assert ("min_amount" in event.changed_fields) is ("min_amount" in values or kept is None)
