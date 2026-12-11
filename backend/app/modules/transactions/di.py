from collections.abc import AsyncIterator
from typing import cast

import httpx
from dishka import Provider, Scope, alias, provide, provide_all

from app.modules.gateways import GatewayCurrencies
from app.modules.plans import AnchorAmountRescaler
from app.modules.subscriptions import (
    OpenOrderCounter,
    OrderFailer,
    PaidOrderHold,
    PlanDiscountUsage,
)
from app.modules.transactions.checkout_pricing import CheckoutPricer
from app.modules.transactions.dispatch import ConfirmStarsPaymentDispatch
from app.modules.transactions.gateways.base import HTTP_TIMEOUT_S, PaymentHttpClient
from app.modules.transactions.gateways.factory import PaymentGatewayFactory
from app.modules.transactions.gateways.registry import RegistryGatewayCurrencies
from app.modules.transactions.repository import TransactionRepository
from app.modules.transactions.stats_repository import TransactionStatsRepository
from app.modules.transactions.tasks import confirm_stars_payment_task
from app.modules.transactions.unpaid_orders import FreeOrderFailer, PaidOrderHolder
from app.modules.transactions.usecases import (
    CheckTransactionPaymentUseCase,
    ConfirmStarsPaymentUseCase,
    CreateCheckoutUseCase,
    CreateTestPaymentUseCase,
    FulfillTransactionUseCase,
    GetOwnTransactionUseCase,
    GetPaymentWaitlistCountUseCase,
    GetTestPaymentStatusUseCase,
    GetTransactionSummaryUseCase,
    GetTransactionUseCase,
    HandlePaymentWebhookUseCase,
    JoinPaymentWaitlistUseCase,
    ListOwnTransactionsUseCase,
    ListPaymentMethodsUseCase,
    ListTransactionGatewaysUseCase,
    ListTransactionsUseCase,
    ListUnratedAnchorAmountsUseCase,
    MarkOrderFulfilledUseCase,
    NotifyPaymentWaitlistUseCase,
    PreviewRefundUseCase,
    PruneExpiredTransactionsUseCase,
    QuoteCheckoutUseCase,
    RateUnratedAnchorAmountsUseCase,
    ReconcilePaidTransactionsUseCase,
    RefundTransactionUseCase,
    ValidateStarsPreCheckoutUseCase,
)
from app.modules.transactions.waitlist_repository import WaitlistClaims, WaitlistRepository


class TransactionsProvider(Provider):
    scope = Scope.REQUEST

    transaction_repository = provide(TransactionRepository)
    transaction_stats_repository = provide(TransactionStatsRepository)
    waitlist_repository = provide(WaitlistRepository)
    waitlist_claims = provide(WaitlistClaims, scope=Scope.APP)
    checkout_pricer = provide(CheckoutPricer)
    anchor_amount_rescaler = alias(source=TransactionRepository, provides=AnchorAmountRescaler)
    free_order_failer = provide(FreeOrderFailer)
    order_failer = alias(source=FreeOrderFailer, provides=OrderFailer)
    paid_order_holder = provide(PaidOrderHolder)
    paid_order_hold = alias(source=PaidOrderHolder, provides=PaidOrderHold)
    open_order_counter = alias(source=TransactionRepository, provides=OpenOrderCounter)
    plan_discount_usage = alias(source=TransactionRepository, provides=PlanDiscountUsage)
    use_cases = provide_all(
        CreateCheckoutUseCase,
        QuoteCheckoutUseCase,
        RateUnratedAnchorAmountsUseCase,
        CreateTestPaymentUseCase,
        CheckTransactionPaymentUseCase,
        FulfillTransactionUseCase,
        GetTestPaymentStatusUseCase,
        ListTransactionsUseCase,
        ListUnratedAnchorAmountsUseCase,
        ListOwnTransactionsUseCase,
        GetOwnTransactionUseCase,
        ListPaymentMethodsUseCase,
        ListTransactionGatewaysUseCase,
        GetTransactionUseCase,
        GetTransactionSummaryUseCase,
        GetPaymentWaitlistCountUseCase,
        JoinPaymentWaitlistUseCase,
        HandlePaymentWebhookUseCase,
        NotifyPaymentWaitlistUseCase,
        PruneExpiredTransactionsUseCase,
        ReconcilePaidTransactionsUseCase,
        MarkOrderFulfilledUseCase,
        ConfirmStarsPaymentUseCase,
        ValidateStarsPreCheckoutUseCase,
        PreviewRefundUseCase,
        RefundTransactionUseCase,
    )
    payment_gateway_factory = provide(PaymentGatewayFactory, scope=Scope.APP)
    gateway_currencies = provide(
        RegistryGatewayCurrencies, scope=Scope.APP, provides=GatewayCurrencies
    )

    @provide(scope=Scope.APP)
    async def payment_http_client(self) -> AsyncIterator[PaymentHttpClient]:
        async with httpx.AsyncClient(timeout=HTTP_TIMEOUT_S) as client:
            yield PaymentHttpClient(client)

    @provide(scope=Scope.APP)
    def confirm_stars_payment_dispatch(self) -> ConfirmStarsPaymentDispatch:
        return cast(ConfirmStarsPaymentDispatch, confirm_stars_payment_task)


def get_transactions_providers() -> list[Provider]:
    return [TransactionsProvider()]
