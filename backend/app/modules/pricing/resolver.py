from collections.abc import Iterable
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal
from typing import Final, Optional, Protocol, Union

from app.core.constants import ONE_CENT, ZERO_AMOUNT
from app.core.enums import Currency, RoundingMode
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.core.utils.money import round_cents
from app.modules.pricing.dto import (
    BASE_PRICE_PRECISION,
    MIN_BASE_PRICE,
    CurrencyRateDto,
    CurrencyRateTable,
)

_HUNDRED: Final[Decimal] = Decimal("100")
_SMALLEST_AMOUNTS: Final[dict[RoundingMode, Decimal]] = {
    RoundingMode.INTEGER: Decimal(1),
    RoundingMode.DECIMAL_2: ONE_CENT,
}


def _apply_rounding(raw: Decimal, mode: RoundingMode) -> Decimal:
    if mode is RoundingMode.INTEGER:
        return raw.to_integral_value(rounding=ROUND_HALF_UP)
    return round_cents(raw)


def _apply_charm(amount: Decimal, mode: RoundingMode, charm_ending: int) -> Decimal:
    ending = Decimal(charm_ending)
    if mode is RoundingMode.INTEGER:
        period = _HUNDRED
    else:
        period = Decimal("1")
        ending = ending / _HUNDRED
    # smallest k*period + ending that is >= amount
    base = ((amount - ending) / period).to_integral_value(rounding=ROUND_CEILING) * period
    candidate = base + ending
    if candidate < amount:
        candidate = candidate + period
    return candidate


def scale_base_price(price: Decimal, factor: Decimal) -> Decimal:
    if price == 0:
        return price
    return max((price * factor).quantize(BASE_PRICE_PRECISION), MIN_BASE_PRICE)


def round_amount(amount: Decimal, rate: CurrencyRateDto, *, charm: bool = True) -> Decimal:
    rounded = _apply_rounding(amount, rate.rounding_mode)
    if charm and rate.charm_ending is not None:
        rounded = _apply_charm(rounded, rate.rounding_mode, rate.charm_ending)
    if amount > 0 and rounded <= 0:
        # a paid price rounded down to 0 would be a free one
        return _SMALLEST_AMOUNTS[rate.rounding_mode]
    return _apply_rounding(rounded, rate.rounding_mode)


def apply_discounts(price: Decimal, rate: CurrencyRateDto, *percents: int) -> Decimal:
    """The price with each percent off in turn: -20% and -10% make -28%, 100% makes it free."""
    if price == 0 or any(percent >= 100 for percent in percents):
        # free stays free
        return ZERO_AMOUNT
    if not any(percents):
        return price
    discounted = price
    for percent in percents:
        discounted *= _HUNDRED - Decimal(percent)
    return round_amount(discounted / _HUNDRED ** len(percents), rate, charm=False)


def apply_markup(price: Decimal, rate: CurrencyRateDto, percent: Union[int, Decimal]) -> Decimal:
    """The price raised by a markup (the customer's, the payment method's); free stays free."""
    if price == 0 or percent <= 0:
        return price
    # no charm ending: on a price already ending in it, the next one up can be +30% for a +5% markup
    return round_amount(price * (_HUNDRED + Decimal(percent)) / _HUNDRED, rate, charm=False)


def resolve_price(
    base_anchor: Decimal,
    currency: Currency,
    override: Optional[Decimal],
    rates: CurrencyRateTable,
) -> Decimal:
    rate: CurrencyRateDto = rates.for_currency(currency)

    if base_anchor == 0:
        # a free trial stays free in every currency, past pins
        return ZERO_AMOUNT
    if override is not None:
        return override

    return round_amount(base_anchor * rate.rate, rate)


class PriceOverride(Protocol):
    @property
    def currency(self) -> Currency: ...

    @property
    def price(self) -> Decimal: ...


def price_for(
    base_price: Decimal,
    overrides: Iterable[PriceOverride],
    currency: Currency,
    rates: CurrencyRateTable,
) -> Decimal:
    # what a plan duration or add-on costs in `currency`: its pinned price, else the converted base
    override = next((o.price for o in overrides if o.currency is currency), None)
    return resolve_price(base_price, currency, override, rates)


def convert_for_report(
    amount: Decimal, from_currency: Currency, to_currency: Currency, rates: CurrencyRateTable
) -> Decimal:
    # display only: no rounding mode or charm ending (unlike resolve_price),
    # just cut to cents, or the raw quotient ships ~28 digits
    if from_currency == to_currency:
        return amount
    return round_cents(rates.convert(amount, from_currency, to_currency))


def assert_overridable_currency(currency: Currency, anchor: Currency) -> None:
    # the anchor price is the base every other currency converts from
    if currency == anchor:
        raise ValidationError(
            "Cannot override the anchor currency's price",
            code=ErrorCode.ANCHOR_PRICE_NOT_OVERRIDABLE,
        )
