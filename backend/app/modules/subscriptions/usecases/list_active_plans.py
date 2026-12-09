import hmac
from datetime import datetime
from decimal import Decimal
from typing import Optional

from app.core.db.uow import UnitOfWork
from app.core.enums import Currency, PlanAvailability
from app.core.exceptions import ValidationError
from app.core.security.permissions import Permission
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.plans import PlanDto, PlanRepository, project_constructor_catalog
from app.modules.pricing import (
    CurrencyRateTable,
    PricingRepository,
    apply_discounts,
    apply_markup,
    price_for,
)
from app.modules.subscriptions.dto import (
    CatalogDurationDto,
    CatalogPlanDto,
    CatalogPriceDto,
    ListActivePlansDto,
    PlanCatalogDto,
)
from app.modules.subscriptions.eligibility import PurchaseEligibility
from app.modules.subscriptions.ports import PlanDiscountUsage
from app.modules.users import UserDto


def _to_catalog_plan(
    plan: PlanDto,
    rates: CurrencyRateTable,
    now: datetime,
    user: UserDto,
    *,
    renewal: bool,
    discount_uses: int,
) -> CatalogPlanDto:
    discount = plan.active_discount(now, discount_uses)
    return CatalogPlanDto(
        id=plan.id,
        name=plan.display_name(user.language),
        description=plan.display_description(user.language),
        badge=plan.badge,
        type=plan.type,
        traffic_limit_strategy=plan.traffic_limit_strategy,
        traffic_limit=plan.traffic_limit,
        device_limit=plan.device_limit,
        is_trial=plan.is_trial,
        allow_renewal=plan.allow_renewal,
        order_index=plan.order_index,
        icon_emoji_id=plan.icon_emoji_id,
        icon_emoji_fallback=plan.icon_emoji_fallback,
        durations=[
            CatalogDurationDto(
                days=duration.days,
                order_index=duration.order_index,
                prices=[
                    _catalog_price(
                        apply_markup(
                            price_for(duration.base_price, duration.overrides, currency, rates),
                            rates.for_currency(currency),
                            user.markup_percent,
                        ),
                        currency,
                        rates,
                        discount,
                    )
                    for currency in Currency
                ],
            )
            for duration in (plan.renewable_durations() if renewal else plan.sellable_durations())
        ],
        discount_percent=discount,
        discount_ends_at=plan.discount_ends_at if discount else None,
    )


def _catalog_price(
    price: Decimal, currency: Currency, rates: CurrencyRateTable, discount: int
) -> CatalogPriceDto:
    # the quote's own formula: the catalog shows what checkout will charge before a user discount
    return CatalogPriceDto(
        currency=currency,
        price=price,
        discounted_price=(
            apply_discounts(price, rates.for_currency(currency), discount) if discount else None
        ),
    )


class ListActivePlansUseCase(UseCase[ListActivePlansDto, PlanCatalogDto, UserDto]):
    required_permission = Permission.PUBLIC

    def __init__(
        self,
        plan_repository: PlanRepository,
        pricing_repository: PricingRepository,
        eligibility: PurchaseEligibility,
        uow: UnitOfWork,
        plan_discount_usage: PlanDiscountUsage,
    ) -> None:
        self._plan_repository = plan_repository
        self._pricing_repository = pricing_repository
        self._eligibility = eligibility
        self._uow = uow
        self._plan_discount_usage = plan_discount_usage

    async def _execute(self, actor: UserDto, data: Optional[ListActivePlansDto]) -> PlanCatalogDto:
        code = data.plan_code if data is not None else None
        renew_id = data.renew_subscription_id if data is not None else None
        async with self._uow:
            # a plan off sale may still renew
            plans = await (
                self._plan_repository.list_all()
                if renew_id is not None
                else self._plan_repository.list_active()
            )
            if renew_id is not None:
                try:
                    purchasable = await self._eligibility.renewable(plans, actor.id, renew_id)
                except ValidationError:
                    # someone else's subscription: nothing to renew
                    purchasable = []
            elif code is None:
                # LINK plans are reachable only by code or link, a trial only by
                # the trial button (GetAvailableTrialUseCase picks the one to offer)
                purchasable = await self._eligibility.purchasable(
                    [
                        plan
                        for plan in plans
                        if plan.availability != PlanAvailability.LINK and not plan.is_trial
                    ],
                    actor,
                )
            else:
                purchasable = await self._eligibility.purchasable(
                    [
                        plan
                        for plan in plans
                        if hmac.compare_digest(plan.public_code.encode(), code.encode())
                    ],
                    actor,
                )
            rates = await self._pricing_repository.get_rate_table()
            now = datetime_now()
            limited = {
                plan.id: plan.discount_starts_at
                for plan in purchasable
                if plan.discount_purchase_limit is not None and plan.active_discount(now)
            }
            uses = await self._plan_discount_usage.count_paid_plan_discounts(actor.id, limited)
            constructor_catalog = (
                project_constructor_catalog(
                    await self._plan_repository.get_constructor_settings(), purchasable
                )
                if (
                    data is not None
                    and data.include_constructor
                    and renew_id is None
                    and code is None
                )
                else None
            )
        renewal = renew_id is not None
        return PlanCatalogDto(
            plans=[
                _to_catalog_plan(
                    plan,
                    rates,
                    now,
                    actor,
                    renewal=renewal,
                    discount_uses=uses.get(plan.id, 0),
                )
                for plan in purchasable
                if (plan.renewable_durations() if renewal else plan.sellable_durations())
            ],
            anchor_currency=rates.anchor,
            constructor_catalog=constructor_catalog,
        )
