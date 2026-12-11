from loguru import logger

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.enums import PaymentGatewayType
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.core.ports import EventPublisher
from app.core.security.permissions import Permission
from app.core.usecase import UseCase
from app.modules.gateways.dto import PaymentGatewayDto, UpdateGatewaySettingsDto
from app.modules.gateways.events import GatewayChangedEvent
from app.modules.gateways.field_catalog import (
    gateway_settings_error,
    is_gateway_configured,
    validate_gateway_field_keys,
    validate_gateway_field_values,
    validate_min_amount,
)
from app.modules.gateways.gateway_settings import (
    MIN_AMOUNT_KEY,
    recurring_notice_precedes_charge,
)
from app.modules.gateways.ports import GatewayCurrencies
from app.modules.gateways.repository import GatewayRepository
from app.modules.pricing import PricingRepository


class UpdateGatewaySettingsUseCase(UseCase[UpdateGatewaySettingsDto, PaymentGatewayDto]):
    required_permission = Permission.GATEWAYS_UPDATE

    def __init__(
        self,
        gateway_repository: GatewayRepository,
        event_publisher: EventPublisher,
        uow: UnitOfWork,
        currencies: GatewayCurrencies,
        pricing_repository: PricingRepository,
    ) -> None:
        self._gateway_repository = gateway_repository
        self._event_publisher = event_publisher
        self._uow = uow
        self._currencies = currencies
        self._pricing_repository = pricing_repository

    async def _execute(self, actor: Actor, data: UpdateGatewaySettingsDto) -> PaymentGatewayDto:
        validate_gateway_field_keys(data.type, data.values)
        validate_gateway_field_values(data.type, data.values)

        async with self._uow:
            # locked: two saves each fine on their own could merge into a broken mode
            current = await self._gateway_repository.get_raw_settings_for_update(data.type)
            # a switch saved before the fields it needs would take a working gateway down
            if is_gateway_configured(data.type, current):
                error = gateway_settings_error(data.type, {**current, **data.values})
                if error is not None:
                    raise ValidationError(
                        f"Settings of gateway '{data.type.value}' would stop working",
                        code=error,
                    )
            if data.type is PaymentGatewayType.YOOKASSA and not recurring_notice_precedes_charge(
                {**current, **data.values}
            ):
                raise ValidationError(
                    "The auto-renewal notice must come no later than the charge",
                    code=ErrorCode.GATEWAY_NOTICE_AFTER_CHARGE,
                )
            values = data.values
            currency = self._currencies.currency_of(data.type, {**current, **values})
            # the minimum is a number in the old currency: kept, it would charge 100 USD for 100 RUB
            if (
                MIN_AMOUNT_KEY not in values
                and current.get(MIN_AMOUNT_KEY, "").strip()
                and currency is not self._currencies.currency_of(data.type, current)
            ):
                values = {**values, MIN_AMOUNT_KEY: ""}
            raw_min_amount = values.get(MIN_AMOUNT_KEY, "").strip()
            if raw_min_amount:
                rate = (await self._pricing_repository.get_rate_table()).for_currency(currency)
                validate_min_amount(raw_min_amount, rate.rounding_mode)
            gateway = await self._gateway_repository.update_settings(data.type, values)
            await self._event_publisher.publish(
                GatewayChangedEvent(
                    actor=actor,
                    action="settings",
                    gateway_type=data.type,
                    changed_fields=sorted(values),
                )
            )
        logger.info(f"{actor.log} Updated settings of gateway '{data.type.value}'")
        return gateway
