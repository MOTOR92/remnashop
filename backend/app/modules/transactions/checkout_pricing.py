import hmac
from decimal import Decimal
from typing import Optional

from loguru import logger

from app.core.constants import ZERO_AMOUNT
from app.core.db.uow import UnitOfWork
from app.core.enums import Currency, PaymentGatewayType, PaymentMethodKind, PlanAvailability
from app.core.error_codes import ErrorCode
from app.core.exceptions import NotFoundError
from app.core.utils.time import datetime_now
from app.modules.gateways import GatewayRepository, gateway_min_amount, markup_method
from app.modules.plans import PlanDto, PlanRepository
from app.modules.pricing import PricingRepository
from app.modules.settings import SettingsRepository
from app.modules.subscriptions import (
    ChangeCreditCalculator,
    PurchaseEligibility,
    SubscriptionRepository,
    get_owned_target,
)
from app.modules.transactions.dto import PriceQuote
from app.modules.transactions.gateways.registry import gateway_currency
from app.modules.transactions.ports import PromocodeLiveness
from app.modules.transactions.pricing import min_amount_on_step, quote_price
from app.modules.transactions.repository import TransactionRepository
from app.modules.users import UserDto, UserRepository


def link_code_matches(plan: PlanDto, plan_code: Optional[str]) -> bool:
    if plan.availability is not PlanAvailability.LINK:
        return True
    # bytes: compare_digest refuses a str with non-ASCII characters
    return plan_code is not None and hmac.compare_digest(
        plan_code.encode(), plan.public_code.encode()
    )


class CheckoutPricer:
    """The pricing path shared by checkout and its quote, so both name the same price."""

    def __init__(
        self,
        plan_repository: PlanRepository,
        user_repository: UserRepository,
        eligibility: PurchaseEligibility,
        pricing_repository: PricingRepository,
        uow: UnitOfWork,
        promocode_liveness: PromocodeLiveness,
        subscription_repository: SubscriptionRepository,
        settings_repository: SettingsRepository,
        change_credit_calculator: ChangeCreditCalculator,
        gateway_repository: GatewayRepository,
        transaction_repository: TransactionRepository,
    ) -> None:
        self._plan_repository = plan_repository
        self._user_repository = user_repository
        self._eligibility = eligibility
        self._pricing_repository = pricing_repository
        self._uow = uow
        self._promocode_liveness = promocode_liveness
        self._subscription_repository = subscription_repository
        self._settings_repository = settings_repository
        self._change_credit_calculator = change_credit_calculator
        self._gateway_repository = gateway_repository
        self._transaction_repository = transaction_repository

    async def load_purchasable_plan(
        self,
        user_id: int,
        plan_id: int,
        plan_code: Optional[str],
        renew_subscription_id: Optional[int] = None,
    ) -> tuple[PlanDto, UserDto]:
        plan = await self._plan_repository.get_by_id(plan_id)
        user = await self._user_repository.find_by_id(user_id)
        if user is None:
            raise NotFoundError(f"User '{user_id}' not found", code=ErrorCode.USER_NOT_FOUND)

        if renew_subscription_id is not None:
            allowed = bool(
                await self._eligibility.renewable([plan], user.id, renew_subscription_id)
            )
        else:
            allowed = await self._eligibility.is_purchasable(plan, user) and link_code_matches(
                plan, plan_code
            )
        if not allowed:
            # Same answer as a missing plan: a distinct one would let anyone
            # walk plan ids and learn which hidden plans exist.
            raise NotFoundError(f"Plan '{plan_id}' not found", code=ErrorCode.PLAN_NOT_FOUND)
        return plan, user

    async def drop_dead_promocode_discounts(self, user: UserDto) -> UserDto:
        sources = {
            source
            for source in (user.personal_discount_promocode_id, user.purchase_discount_promocode_id)
            if source is not None
        }
        if not sources:
            return user
        async with self._uow:
            dead = {
                source for source in sources if not await self._promocode_liveness.is_live(source)
            }
            if not dead:
                return user
            await self._user_repository.clear_discounts_from(dead, user_id=user.id)
            refreshed = await self._user_repository.find_by_id(user.id)
        if refreshed is None:
            raise NotFoundError(f"User '{user.id}' not found", code=ErrorCode.USER_NOT_FOUND)
        logger.info(f"{user.log} Dropped discounts from ended promocodes {sorted(dead)}")
        return refreshed

    async def change_credit(
        self,
        user_id: int,
        target_subscription_id: Optional[int],
        duration_days: int,
        currency: Currency,
    ) -> Decimal:
        if target_subscription_id is None or duration_days != 0:
            return ZERO_AMOUNT
        async with self._uow:
            target = await get_owned_target(
                self._subscription_repository, target_subscription_id, user_id
            )
            if not (await self._settings_repository.get_shop_settings()).plan_change_credit_enabled:
                return ZERO_AMOUNT
        return await self._change_credit_calculator.unlimited_credit(target, currency)

    async def anchor_currency(self) -> Currency:
        async with self._uow:
            return (await self._pricing_repository.get_settings()).anchor_currency

    async def quote(
        self,
        plan: PlanDto,
        duration_days: int,
        currency: Currency,
        user: UserDto,
        *,
        for_change: bool = False,
        change_credit: Decimal = ZERO_AMOUNT,
        method_markup_percent: Decimal = ZERO_AMOUNT,
        gateway_min_amount: Optional[Decimal] = None,
    ) -> PriceQuote:
        async with self._uow:
            rates = await self._pricing_repository.get_rate_table()
            uses = await self.plan_discount_uses(plan, user.id)
            return quote_price(
                plan,
                duration_days,
                currency,
                user,
                rates,
                for_change=for_change,
                change_credit=change_credit,
                method_markup_percent=method_markup_percent,
                gateway_min_amount=gateway_min_amount,
                plan_discount_uses=uses,
            )

    async def plan_discount_uses(self, plan: PlanDto, user_id: int) -> int:
        """Inside the caller's unit of work. 0 for a plan without a running limited sale."""
        now = datetime_now()
        if plan.discount_purchase_limit is None or not plan.active_discount(now):
            return 0
        counts = await self._transaction_repository.count_plan_discount_uses(
            user_id, {plan.id: plan.discount_starts_at}, now
        )
        return counts.get(plan.id, 0)

    async def method_markup(
        self, gateway_type: Optional[PaymentGatewayType], method: Optional[PaymentMethodKind]
    ) -> Decimal:
        if gateway_type is None:
            return ZERO_AMOUNT
        async with self._uow:
            return await self._gateway_repository.find_markup_percent(
                gateway_type, markup_method(gateway_type, method)
            )

    async def gateway_min_amount(
        self, gateway_type: Optional[PaymentGatewayType], currency: Currency
    ) -> Optional[Decimal]:
        if gateway_type is None:
            return None
        async with self._uow:
            settings = await self._gateway_repository.get_raw_settings(gateway_type)
            # stored in the gateway's own currency, meaningless in any other
            if gateway_currency(gateway_type, settings) is not currency:
                return None
            rate = (await self._pricing_repository.get_rate_table()).for_currency(currency)
        # as the quote charges it: a consent's limit below it would refuse the renewal
        return min_amount_on_step(gateway_min_amount(settings, currency), rate)
