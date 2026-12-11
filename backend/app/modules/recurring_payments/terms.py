from decimal import Decimal
from hashlib import sha256
from typing import Final, Optional

from babel.numbers import format_decimal

from app.core.constants import ZERO_AMOUNT
from app.core.enums import Currency, Locale, PurchaseChannel, PurchaseType
from app.modules.pricing import CurrencyRateDto, apply_markup
from app.modules.recurring_payments.dto import RecurringTerms
from app.modules.recurring_payments.policy import (
    METHOD_RETENTION_DAYS,
    PENDING_TIMEOUT_HOURS,
    RETRY_OFFSETS_HOURS,
    RecurringPolicy,
)
from app.modules.recurring_payments.ports import RecurringTermsTexts

TERMS_VERSION: Final[str] = "1"


def renewal_amount_limit(
    base_price: Decimal,
    rate: CurrencyRateDto,
    method_markup_percent: Decimal,
    gateway_min_amount: Optional[Decimal],
) -> Decimal:
    # what a consent given now holds: the card's method markup, then the gateway's minimum
    limit = (
        apply_markup(base_price, rate, method_markup_percent)
        if method_markup_percent
        else base_price
    )
    if limit > 0 and gateway_min_amount is not None:
        return max(limit, gateway_min_amount)
    return limit


async def build_recurring_terms(
    *,
    texts: RecurringTermsTexts,
    policy: RecurringPolicy,
    user_id: int,
    plan_id: int,
    target_subscription_id: Optional[int],
    purchase_type: PurchaseType,
    initial_amount: Decimal,
    amount_limit: Decimal,
    currency: Currency,
    duration_days: int,
    locale: Locale,
    channel: PurchaseChannel,
    method_markup_percent: Decimal = ZERO_AMOUNT,
    gateway_min_amount: Optional[Decimal] = None,
) -> RecurringTerms:
    amount = Decimal(format(amount_limit.normalize(), "f"))
    initial = Decimal(format(initial_amount.normalize(), "f"))
    # a one-day plan must not be charged again right after its purchase
    lead_minutes = min(policy.lead_minutes, duration_days * 24 * 60 // 2)
    rendered = await texts.render(
        locale,
        channel,
        {
            # grouped as the locale writes numbers: "16 915", "16,915"
            "initial": format_decimal(initial, locale=locale.value),
            # a renewal switched on later charges nothing now: its line is left out
            "has_initial": "yes" if initial > 0 else "no",
            "amount": format_decimal(amount, locale=locale.value),
            "currency": currency.value,
            "currency_symbol": currency.symbol,
            "days": duration_days,
            "lead_hours": lead_minutes // 60,
            # sent by the charge itself when the notice lead is shorter than the charge lead
            "notice_hours": min(
                max(policy.notice_lead_minutes, lead_minutes), duration_days * 24 * 60
            )
            // 60,
            "retry_hours": ", ".join(str(hour) for hour in RETRY_OFFSETS_HOURS),
            "retry_minutes": policy.retry_minutes,
            "overdue_hours": policy.max_overdue_hours,
            "retention_days": METHOD_RETENTION_DAYS,
        },
    )
    terms = RecurringTerms(
        version=TERMS_VERSION,
        terms_id="",
        user_id=user_id,
        plan_id=plan_id,
        target_subscription_id=target_subscription_id,
        purchase_type=purchase_type,
        initial_amount=initial,
        amount_limit=amount,
        currency=currency,
        duration_days=duration_days,
        method_markup_percent=method_markup_percent,
        gateway_min_amount=gateway_min_amount,
        lead_minutes=lead_minutes,
        retry_minutes=policy.retry_minutes,
        max_overdue_hours=policy.max_overdue_hours,
        retry_offsets_hours=RETRY_OFFSETS_HOURS,
        pending_timeout_hours=PENDING_TIMEOUT_HOURS,
        locale=locale,
        summary=rendered.summary,
        text=rendered.text,
    )
    # the fingerprint binds the displayed text to this customer, selection and policy
    return terms.model_copy(
        update={"terms_id": sha256(terms.model_dump_json().encode()).hexdigest()}
    )
