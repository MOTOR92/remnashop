from decimal import ROUND_CEILING, Decimal
from typing import Optional

from app.core.constants import ONE_CENT, ZERO_AMOUNT
from app.core.enums import Currency, DiscountSource, RoundingMode
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.core.utils.time import datetime_now
from app.modules.plans import PlanDto
from app.modules.pricing import (
    CurrencyRateDto,
    CurrencyRateTable,
    apply_discounts,
    apply_markup,
    convert_for_report,
    price_for,
    round_amount,
)
from app.modules.transactions.dto import PriceQuote
from app.modules.users import UserDto


def _base_price(
    plan: PlanDto, duration_days: int, currency: Currency, rates: CurrencyRateTable
) -> Decimal:
    for duration in plan.sellable_durations():
        if duration.days != duration_days:
            continue
        return price_for(duration.base_price, duration.overrides, currency, rates)
    raise ValidationError(
        f"Plan has no duration of '{duration_days}' days",
        code=ErrorCode.PLAN_DURATION_NOT_FOUND,
    )


def _effective_discount(user: UserDto) -> tuple[int, DiscountSource, Optional[int]]:
    # (percent, source, promocode that set it); a tie goes to the earlier source
    candidates = (
        (user.personal_discount, DiscountSource.PERSONAL, user.personal_discount_promocode_id),
        (user.purchase_discount, DiscountSource.PURCHASE, user.purchase_discount_promocode_id),
        (user.loyalty_discount, DiscountSource.LOYALTY, None),
    )
    percent, source, promocode_id = max(candidates, key=lambda candidate: candidate[0])
    if percent <= 0:
        return 0, DiscountSource.NONE, None
    return min(percent, 100), source, promocode_id


def _after_credit(base_price: Decimal, credit: Decimal, rate: CurrencyRateDto) -> Decimal:
    if credit <= 0:
        return base_price
    rest = base_price - credit
    return round_amount(rest, rate, charm=False) if rest > 0 else ZERO_AMOUNT


def min_amount_on_step(min_amount: Decimal, rate: CurrencyRateDto) -> Decimal:
    # up, never down: a minimum rounded down is a charge the gateway refuses
    return min_amount.quantize(
        Decimal(1) if rate.rounding_mode is RoundingMode.INTEGER else ONE_CENT,
        rounding=ROUND_CEILING,
    )


def quote_price(
    plan: PlanDto,
    duration_days: int,
    currency: Currency,
    user: UserDto,
    rates: CurrencyRateTable,
    *,
    for_change: bool = False,
    change_credit: Decimal = ZERO_AMOUNT,
    method_markup_percent: Decimal = ZERO_AMOUNT,
    gateway_min_amount: Optional[Decimal] = None,
    plan_discount_uses: int = 0,
) -> PriceQuote:
    rate = rates.for_currency(currency)
    base_price = apply_markup(
        _base_price(plan, duration_days, currency, rates), rate, user.markup_percent
    )
    # what the plan being changed was paid comes off first, discounts apply to the rest
    payable = _after_credit(base_price, change_credit, rate)
    plan_discount_percent = plan.active_discount(datetime_now(), plan_discount_uses)
    if payable == 0 or plan_discount_percent >= 100 or plan.is_trial:
        # already free, or a paid trial: the customer's own discounts (a one-shot
        # one above all) are kept for a real purchase; the plan's sale still applies
        discount_percent, discount_source, discount_promocode_id = 0, DiscountSource.NONE, None
    else:
        discount_percent, discount_source, discount_promocode_id = _effective_discount(user)

    # applied one after the other: -20% and -10% make -28%, never past 100%
    plan_price = apply_discounts(payable, rate, plan_discount_percent, discount_percent)
    # the payment method's fee comes last: it's what the gateway takes, not part of the plan's price
    method_markup_percent = method_markup_percent if plan_price else ZERO_AMOUNT
    with_markup = apply_markup(plan_price, rate, method_markup_percent)
    marked_up_base = apply_markup(base_price, rate, method_markup_percent)
    final_price, method_base_price = with_markup, marked_up_base
    # the gateway refuses less than its minimum; the raise isn't part of the plan's price
    if gateway_min_amount is not None:
        gateway_min_amount = min_amount_on_step(gateway_min_amount, rate)
        if plan_price > 0:
            final_price = max(with_markup, gateway_min_amount)
        if base_price > 0:
            method_base_price = max(marked_up_base, gateway_min_amount)

    monthly_price = None
    if for_change and duration_days > 0:
        for duration in plan.sellable_durations():
            if duration.days == 30:
                amount = price_for(duration.base_price, duration.overrides, currency, rates)
                regular = apply_markup(amount, rate, user.markup_percent)
                if regular > 0:
                    monthly_price = regular
                break

    return PriceQuote(
        change_credit_monthly_price=monthly_price,
        base_price=base_price,
        discount_percent=discount_percent,
        discount_source=discount_source,
        final_price=final_price,
        # the credit isn't a discount: reports take discounts off what was left to pay
        anchor_base_price=convert_for_report(payable, currency, rates.anchor, rates),
        anchor_final_price=convert_for_report(final_price, currency, rates.anchor, rates),
        discount_promocode_id=discount_promocode_id,
        plan_discount_percent=plan_discount_percent,
        change_credit=change_credit,
        markup_percent=user.markup_percent if base_price else 0,
        plan_price=plan_price,
        method_base_price=method_base_price,
        # from the unraised price: the minimum mustn't inflate the credit
        method_change_credit=marked_up_base - apply_markup(payable, rate, method_markup_percent)
        if method_markup_percent
        else change_credit,
        method_markup_percent=method_markup_percent,
        min_amount_raise=final_price - with_markup,
        gateway_min_amount=gateway_min_amount,
    )
