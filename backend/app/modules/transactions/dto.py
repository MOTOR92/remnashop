from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum, auto
from typing import Final, Literal, Optional

from pydantic import Field

from app.core.constants import DEFAULT_PAGE_SIZE, ZERO_AMOUNT
from app.core.dto import BaseDto, TimestampMixin
from app.core.enums import (
    Currency,
    DiscountSource,
    FulfillmentHold,
    Locale,
    PaymentGatewayType,
    PaymentMethodKind,
    PurchaseChannel,
    PurchaseType,
    TransactionStatus,
)
from app.modules.subscriptions import PlanSnapshot, RollbackPreviewDto
from app.modules.users import UserDto

# time for the normal dispatch + worker run to finish before an order counts as stuck
_GRACE_PERIOD: Final[timedelta] = timedelta(minutes=10)


@dataclass(frozen=True, kw_only=True)
class DailyPaidDto:
    amount: Decimal
    count: int


@dataclass(frozen=True, kw_only=True)
class PriceQuote:
    base_price: Decimal
    discount_percent: int
    discount_source: DiscountSource
    final_price: Decimal
    anchor_base_price: Decimal
    anchor_final_price: Decimal
    discount_promocode_id: Optional[int] = None
    plan_discount_percent: int = 0
    # the customer's markup, already in base_price
    markup_percent: int = 0
    # final_price before the payment method's markup: what the plan was paid, credited on a change
    plan_price: Decimal
    # base_price with the payment method's markup: the most an auto-renewal may charge,
    # and the list price the customer sees for that method
    method_base_price: Decimal
    # change_credit as the customer sees it next to method_base_price, so their difference
    # is what's left to pay with the markup in
    method_change_credit: Decimal
    # the payment method's, on top of plan_price; 0 for a free order
    method_markup_percent: Decimal = ZERO_AMOUNT
    # final_price over plan_price with the method's markup, up to the gateway's minimum
    min_amount_raise: Decimal = ZERO_AMOUNT
    # the gateway's minimum this quote was held to, on the currency's step
    gateway_min_amount: Optional[Decimal] = None
    # what the unlimited subscription being changed was paid, off base_price
    change_credit: Decimal = ZERO_AMOUNT
    # days a change to a fixed-term plan adds for the unused part of the old one
    change_credit_days: int = 0
    change_credit_monthly_price: Optional[Decimal] = None


@dataclass(frozen=True, kw_only=True)
class ListPaymentMethodsDto:
    # the bot or a Mini App session, where Telegram's payment rules apply
    in_telegram: bool
    # the client sends a row's method at checkout; one that doesn't gets one row per gateway
    split_methods: bool = False


@dataclass(frozen=True, kw_only=True)
class PaymentMethodDto:
    gateway_type: PaymentGatewayType
    currency: Currency
    # gateway-name.<TYPE> in the customer's language, as the bot shows it;
    # gateway-method-name.<METHOD|ALL> for a row of a gateway split into methods
    name: str
    # None: the gateway's own page picks how to pay
    method: Optional[PaymentMethodKind] = None
    requires_email: bool = False
    # False once the shop sends its own payment email: a customer's would be ignored
    asks_email: bool = True
    recurring_available: bool = False
    recurring_required: bool = False
    is_recommended: bool = False


class TransactionDto(BaseDto, TimestampMixin):
    user_id: int
    plan_id: Optional[int]
    plan_snapshot: PlanSnapshot
    previous_plan_snapshot: Optional[PlanSnapshot] = None
    duration_days: int
    currency: Currency
    purchase_type: PurchaseType
    channel: PurchaseChannel
    target_subscription_id: Optional[int] = None
    # None: a free order, nothing was paid through a gateway
    gateway_type: Optional[PaymentGatewayType] = None
    external_payment_id: Optional[str] = None
    gateway_account: Optional[str] = None
    payment_method: Optional[PaymentMethodKind] = None
    status: TransactionStatus = TransactionStatus.PENDING
    base_price: Decimal
    discount_percent: int = 0
    discount_source: DiscountSource = DiscountSource.NONE
    plan_discount_percent: int = 0
    markup_percent: int = 0
    method_markup_percent: Decimal = ZERO_AMOUNT
    min_amount_raise: Decimal = ZERO_AMOUNT
    final_price: Decimal
    change_credit: Decimal = ZERO_AMOUNT
    anchor_base_price: Decimal
    anchor_final_price: Decimal
    discount_promocode_id: Optional[int] = None
    discount_from_promocode: bool = False
    customer_email: Optional[str] = None
    idempotency_key: str
    expires_at: datetime
    fulfilled_at: Optional[datetime] = None
    fulfilled_subscription_id: Optional[int] = None
    added_days: Optional[int] = None
    paid_at: Optional[datetime] = None
    is_test: bool = False
    recurring_consent_id: Optional[int] = None
    is_recurring: bool = False
    yookassa_receipt_vat_code: Optional[int] = None
    # only from an authenticated provider status response; never leaves the API
    saved_payment_method_id: Optional[str] = Field(default=None, repr=False)
    payment_method_shop_id: Optional[str] = None
    fulfillment_hold: Optional[FulfillmentHold] = None
    fulfillment_approved: bool = False
    purchase_discount_returned: bool = False

    @property
    def plan_paid(self) -> Decimal:
        # the plan's share of the total: a plan-change credit never hands back the method's fee
        # or the top-up to the gateway's minimum
        if self.method_markup_percent or self.min_amount_raise:
            return self.plan_snapshot.price_paid
        return self.final_price


@dataclass(frozen=True, kw_only=True)
class TransactionWithUserDto:
    order: TransactionDto
    user: Optional[UserDto]


@dataclass(frozen=True, kw_only=True)
class CreateTransactionDto:
    user_id: int
    plan_id: Optional[int]
    plan_snapshot: PlanSnapshot
    duration_days: int
    currency: Currency
    purchase_type: PurchaseType
    channel: PurchaseChannel
    target_subscription_id: Optional[int]
    gateway_type: Optional[PaymentGatewayType]
    gateway_account: Optional[str] = None
    payment_method: Optional[PaymentMethodKind] = None
    base_price: Decimal
    discount_percent: int
    discount_source: DiscountSource
    plan_discount_percent: int = 0
    markup_percent: int = 0
    method_markup_percent: Decimal = ZERO_AMOUNT
    min_amount_raise: Decimal = ZERO_AMOUNT
    final_price: Decimal
    anchor_base_price: Decimal
    anchor_final_price: Decimal
    customer_email: Optional[str]
    discount_promocode_id: Optional[int] = None
    discount_from_promocode: bool = False
    idempotency_key: str
    expires_at: datetime
    previous_plan_snapshot: Optional[PlanSnapshot] = None
    is_test: bool = False
    recurring_consent_id: Optional[int] = None
    is_recurring: bool = False
    yookassa_receipt_vat_code: Optional[int] = None
    change_credit: Decimal = ZERO_AMOUNT


@dataclass(frozen=True, kw_only=True)
class StarsPreCheckoutDto:
    telegram_id: int
    payload: str
    currency: str
    total_amount: int


@dataclass(frozen=True, kw_only=True)
class StarsPaymentDto:
    telegram_id: int
    payload: str
    currency: str
    total_amount: int
    charge_id: str


@dataclass(frozen=True, kw_only=True)
class CreateCheckoutDto:
    recurring_consent: bool = False
    recurring_terms_id: Optional[str] = None
    consent_event_id: Optional[str] = None
    plan_id: int
    duration_days: int
    currency: Currency
    purchase_type: PurchaseType
    channel: PurchaseChannel
    # None: only for an order that turns out free, recorded without a gateway
    gateway_type: Optional[PaymentGatewayType]
    # the bot or a Mini App session, where Telegram's payment rules apply
    in_telegram: bool
    # a method of a gateway split into methods; None: the gateway's own page
    payment_method: Optional[PaymentMethodKind] = None
    target_subscription_id: Optional[int] = None
    customer_email: Optional[str] = None
    # required for a LINK plan: the link's code is what grants access to it
    plan_code: Optional[str] = None
    return_to: Literal["default", "cabinet"] = "default"
    legal_locale: Optional[Locale] = None
    client_ip: Optional[str] = None
    # the total the customer was shown; None skips the check
    expected_price: Optional[Decimal] = None
    # the customer's earlier unpaid order this one replaces, e.g. after going back
    # to pick another duration: it would otherwise hold the slot and the discount
    replaces_order_id: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class QuoteCheckoutDto:
    plan_id: int
    duration_days: int
    currency: Currency
    # the payment method the price is for; none: the price before a method is chosen
    gateway_type: Optional[PaymentGatewayType] = None
    payment_method: Optional[PaymentMethodKind] = None
    plan_code: Optional[str] = None
    renew_subscription_id: Optional[int] = None
    # a CHANGE quote: the subscription being changed, for its credit
    change_subscription_id: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class PaymentTextDto:
    # in Russian: the fiscal receipt and the Russian providers' payment pages
    description: str
    # Telegram Stars' invoice and Crypto Bot, in the customer's language
    title: str
    localized_description: str


class CheckoutResultDto(BaseDto):
    order_id: int
    confirmation_url: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class CreateTestPaymentDto:
    gateway_type: PaymentGatewayType
    # the channel whose shop is tested, where a gateway has one per channel
    channel: PurchaseChannel
    payment_method: Optional[PaymentMethodKind] = None


@dataclass(frozen=True, kw_only=True)
class TestPaymentDto:
    order_id: int
    confirmation_url: Optional[str]


@dataclass(frozen=True, kw_only=True)
class TransactionSummaryDto:
    report_currency: Currency
    total_count: int
    pending_count: int
    paid_count: int
    conversion_rate: Decimal
    revenue: Decimal
    average_check: Optional[Decimal]
    average_discount: Optional[Decimal]
    # paid orders' base price minus what was actually paid, in report_currency
    discount_amount: Decimal
    refunded_amount: Decimal


@dataclass(frozen=True, kw_only=True)
class GetTransactionSummaryDto:
    status: Optional[TransactionStatus] = None
    gateway_type: Optional[PaymentGatewayType] = None
    purchase_type: Optional[PurchaseType] = None
    created_from: Optional[datetime] = None
    created_to: Optional[datetime] = None
    search: Optional[str] = None
    user_id: Optional[int] = None
    subscription_id: Optional[int] = None
    unfulfilled: bool = False


@dataclass(frozen=True, kw_only=True)
class WebhookRequest:
    body: bytes
    headers: dict[str, str]
    client_ip: str = ""


@dataclass(frozen=True, kw_only=True)
class HandleWebhookDto:
    gateway_type: PaymentGatewayType
    request: WebhookRequest


@dataclass(frozen=True, kw_only=True)
class ListTransactionsDto:
    status: Optional[TransactionStatus] = None
    gateway_type: Optional[PaymentGatewayType] = None
    purchase_type: Optional[PurchaseType] = None
    created_from: Optional[datetime] = None
    created_to: Optional[datetime] = None
    search: Optional[str] = None
    user_id: Optional[int] = None
    unfulfilled: bool = False
    # keyset cursor: orders listed after this one, so new orders don't shift "load more"
    before_id: Optional[int] = None
    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE


@dataclass(frozen=True, kw_only=True)
class ListOwnTransactionsDto:
    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE


@dataclass(frozen=True, kw_only=True)
class ReconcilePaidTransactionsDto:
    grace_period: timedelta = _GRACE_PERIOD


@dataclass(frozen=True, kw_only=True)
class MarkOrderFulfilledDto:
    payment_key: str
    subscription_id: int
    added_days: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class PaidTransactionDto:
    transaction_id: int
    user_id: int
    paid_at: datetime
    currency: Currency
    final_price: Decimal
    anchor_final_price: Decimal
    anchor_base_price: Decimal
    discount_percent: int
    plan_discount_percent: int
    discount_promocode_id: Optional[int]
    purchase_type: PurchaseType
    plan_id: Optional[int]
    plan_name: str
    duration_days: int
    # None: a free order
    gateway_type: Optional[PaymentGatewayType]
    channel: PurchaseChannel
    # plan_snapshot's price_paid; None in a snapshot written before it existed
    price_paid: Optional[Decimal]

    @property
    def user_discount_amount(self) -> Decimal:
        # the user's own discount only, on top of the plan's; the method markup and the
        # gateway-minimum raise sit in final_price, not in the plan's price
        after_plan = self.anchor_base_price * (100 - self.plan_discount_percent) / 100
        if self.final_price == 0:
            return after_plan
        price_paid = self.final_price if self.price_paid is None else self.price_paid
        return after_plan - self.anchor_final_price * price_paid / self.final_price


@dataclass(frozen=True, kw_only=True)
class PaidTotalsDto:
    payments: int
    paying_users: int
    revenue: Decimal  # anchor currency


@dataclass(frozen=True, kw_only=True)
class PayerSummaryDto:
    user_id: int
    payments: int
    renewals: int
    spent: Decimal  # anchor currency
    first_paid_at: datetime
    last_paid_at: datetime
    first_plan_name: str


@dataclass(frozen=True, kw_only=True)
class PaymentAttemptDto:
    gateway_type: PaymentGatewayType
    status: TransactionStatus
    anchor_final_price: Decimal


@dataclass(frozen=True, kw_only=True)
class NotifyPaymentWaitlistDto:
    outbox_id: int


@dataclass(frozen=True, kw_only=True)
class PaymentWaitlistCountDto:
    total: int


@dataclass(frozen=True, kw_only=True)
class FulfillTransactionDto:
    transaction_id: int
    client_ip: str


@dataclass(frozen=True, kw_only=True)
class CheckTransactionPaymentDto:
    transaction_id: int
    # None for the expiry sweep
    client_ip: Optional[str]


@dataclass(frozen=True, kw_only=True)
class PaymentCheckResultDto:
    transaction: TransactionWithUserDto
    paid: bool


@dataclass(frozen=True, kw_only=True)
class RefundTransactionDto:
    transaction_id: int
    rollback_subscription: bool
    client_ip: str


class RefundRefusal(StrEnum):
    NOT_PAID = auto()
    GATEWAY_NOT_SUPPORTED = auto()
    TEST_ORDER = auto()
    NO_CHARGE_ID = auto()
    NO_PAYER = auto()
    NO_TELEGRAM_ID = auto()
    BOT_NOT_CONFIGURED = auto()


@dataclass(frozen=True, kw_only=True)
class RefundPreviewDto:
    refundable: bool
    reason: Optional[RefundRefusal]
    rollback: Optional[RollbackPreviewDto]


@dataclass(frozen=True, kw_only=True)
class RefundResultDto:
    transaction: TransactionWithUserDto
    rollback_failed: bool
    # YooKassa accepted the refund but hasn't finished it; refund.succeeded marks the order
    refund_pending: bool


@dataclass(frozen=True, kw_only=True)
class UnratedAnchorCountDto:
    currency: Currency
    count: int


@dataclass(frozen=True, kw_only=True)
class RateUnratedAnchorAmountsDto:
    client_ip: str
