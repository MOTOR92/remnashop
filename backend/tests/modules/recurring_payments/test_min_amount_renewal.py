from decimal import Decimal

from app.core.db.models import RecurringConsent
from app.core.enums import PaymentGatewayType
from app.core.utils.time import datetime_now
from app.modules.plans.dto import SetPlanDurationDto
from app.modules.pricing import PricingRepository
from app.modules.recurring_payments.admin_repository import RecurringPaymentAdminRepository
from app.modules.recurring_payments.dto import ListRecurringPaymentsDto, RecurringTerms
from app.modules.recurring_payments.usecases.list_recurring_payments import (
    ListRecurringPaymentsUseCase,
)
from app.modules.users.listing import STAFF_ROLES


async def _cheap_plan(case, plan_repository, uow) -> None:
    async with uow:
        await plan_repository.set_durations(
            case.source.plan_id,
            [SetPlanDurationDto(days=30, order_index=0, base_price=Decimal("50"))],
        )


async def test_renewal_charges_agreed_min_amount_after_owner_changes_it(
    case, session, gateway_repository, plan_repository, transaction_repository, uow
) -> None:
    await _cheap_plan(case, plan_repository, uow)
    mandate = await case.repository.get(case.subscription.id)
    async with uow:
        consent = await session.get(RecurringConsent, mandate.consent_id)
        consent.terms = {**consent.terms, "gateway_min_amount": "100"}
        # raised since the customer agreed: the agreed minimum still applies
        await gateway_repository.update_settings(PaymentGatewayType.YOOKASSA, {"min_amount": "150"})

    await case.worker.system()

    mandate = await case.repository.get(case.subscription.id)
    order = await transaction_repository.get_by_id(mandate.pending_transaction_id)
    assert order.final_price == Decimal("100")
    assert order.min_amount_raise == Decimal("50")
    assert order.plan_snapshot.price_paid == Decimal("50")


async def test_renewal_without_min_amount_unchanged(
    case, session, gateway_repository, plan_repository, transaction_repository, uow
) -> None:
    await _cheap_plan(case, plan_repository, uow)
    mandate = await case.repository.get(case.subscription.id)
    async with uow:
        consent = await session.get(RecurringConsent, mandate.consent_id)
        # a consent given before minimums existed
        consent.terms = {k: v for k, v in consent.terms.items() if k != "gateway_min_amount"}
        await gateway_repository.update_settings(PaymentGatewayType.YOOKASSA, {"min_amount": "150"})

    await case.worker.system()

    mandate = await case.repository.get(case.subscription.id)
    order = await transaction_repository.get_by_id(mandate.pending_transaction_id)
    assert order.final_price == Decimal("50")
    assert order.min_amount_raise == 0


async def test_terms_offered_later_cover_current_min_amount(case, gateway_repository, uow) -> None:
    async with uow:
        await gateway_repository.update_settings(
            PaymentGatewayType.YOOKASSA, {"min_amount": "600.40"}
        )

    terms = (await case.get_state(case.user, case.subscription.id)).terms

    # the step is a whole rouble: a limit of 600.40 would refuse the 601 the renewal charges
    assert terms.amount_limit == Decimal("601")
    assert terms.gateway_min_amount == Decimal("601")


async def test_terms_offered_later_carry_the_default_min_amount(case) -> None:
    terms = (await case.get_state(case.user, case.subscription.id)).terms
    # nothing stored: YooKassa's RUB default
    assert terms.amount_limit == Decimal("500") and terms.gateway_min_amount == Decimal("1")


def test_terms_without_min_amount_read_as_none() -> None:
    stored = {
        "version": "1",
        "terms_id": "x",
        "user_id": 1,
        "plan_id": 1,
        "target_subscription_id": None,
        "purchase_type": "RENEW",
        "initial_amount": "0",
        "amount_limit": "500",
        "currency": "RUB",
        "duration_days": 30,
        "lead_minutes": 60,
        "retry_minutes": 60,
        "retry_offsets_hours": [1],
        "pending_timeout_hours": 1,
        "max_overdue_hours": 1,
        "locale": "ru",
        "summary": "",
        "text": "",
    }
    assert RecurringTerms.model_validate(stored).gateway_min_amount is None


async def test_state_shows_the_consents_limit(case, session, gateway_repository, uow) -> None:
    mandate = await case.repository.get(case.subscription.id)
    async with uow:
        consent = await session.get(RecurringConsent, mandate.consent_id)
        consent.terms = {**consent.terms, "amount_limit": "550", "gateway_min_amount": "550"}
        # raised after the consent: the renewal is still held to 550
        await gateway_repository.update_settings(PaymentGatewayType.YOOKASSA, {"min_amount": "700"})

    state = await case.get_state(case.user, case.subscription.id)

    assert state.amount_limit == Decimal("550")


async def test_state_without_consent_shows_the_current_minimum(
    case, session, gateway_repository, uow
) -> None:
    mandate = await case.repository.get(case.subscription.id)
    async with uow:
        consent = await session.get(RecurringConsent, mandate.consent_id)
        consent.revoked_at = datetime_now()
        await gateway_repository.update_settings(PaymentGatewayType.YOOKASSA, {"min_amount": "700"})

    state = await case.get_state(case.user, case.subscription.id)

    assert state.accepted_terms is None
    assert state.amount_limit == Decimal("700")


async def test_admin_list_shows_the_consents_limit(case, session, uow) -> None:
    mandate = await case.repository.get(case.subscription.id)
    async with uow:
        consent = await session.get(RecurringConsent, mandate.consent_id)
        consent.terms = {**consent.terms, "amount_limit": "550"}

    items, _ = await RecurringPaymentAdminRepository(session).list_page(
        ListRecurringPaymentsDto(), roles=STAFF_ROLES, now=datetime_now()
    )

    assert items[0].amount_limit == Decimal("550")


async def test_admin_list_without_consent_matches_what_the_customer_sees(
    case, session, gateway_repository, uow
) -> None:
    mandate = await case.repository.get(case.subscription.id)
    async with uow:
        consent = await session.get(RecurringConsent, mandate.consent_id)
        consent.revoked_at = datetime_now()
        await gateway_repository.update_settings(PaymentGatewayType.YOOKASSA, {"min_amount": "700"})
    listing = ListRecurringPaymentsUseCase(
        RecurringPaymentAdminRepository(session), uow, PricingRepository(session), case.pricer
    )

    [item], _ = await listing.system(ListRecurringPaymentsDto())
    state = await case.get_state(case.user, case.subscription.id)

    assert item.amount_limit == state.amount_limit == Decimal("700")
