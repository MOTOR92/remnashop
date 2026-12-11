import html
from decimal import Decimal
from typing import Any, Optional

from aiogram_dialog import DialogManager
from dishka import FromDishka
from dishka.integrations.aiogram_dialog import inject
from fluentogram import TranslatorHub, TranslatorRunner

from app.core.constants import USER_KEY
from app.core.enums import (
    Currency,
    DiscountSource,
    LegalDocumentKind,
    PurchaseChannel,
    PurchaseType,
)
from app.core.exceptions import AppError
from app.core.utils.telegram_text import plain_to_html
from app.modules.legal import ListVisibleLegalDocumentsUseCase
from app.modules.recurring_payments import (
    GetCheckoutRecurringTermsUseCase,
    GetOwnRecurringPaymentDto,
    GetOwnRecurringPaymentUseCase,
)
from app.modules.subscriptions import (
    CatalogPlanDto,
    ListActivePlansUseCase,
    ListOwnSubscriptionsUseCase,
    SubscriptionDto,
)
from app.modules.transactions import (
    QuoteCheckoutUseCase,
)
from app.modules.users import UserDto
from app.telegram.dialogs.context import selected_subscription_id
from app.telegram.dialogs.rendering import (
    TrustedHtml,
    label_with_icon,
    plan_title,
    render_window_text,
)
from app.telegram.i18n import (
    format_expiry,
    format_period,
    format_price,
    get_translator,
)
from app.telegram.recurring import consent_callback_id
from app.telegram.routers.purchase.handlers import (
    PAYMENT_URL_KEY,
    PLAN_CODE_KEY,
    RECURRING_ACCEPTED_KEY,
    RECURRING_DECLINED_KEY,
    RECURRING_TERMS_KEY,
    RENEW_TARGET_KEY,
    catalog_query,
    checkout_data,
    checkout_quoter,
    clear_recurring_choice,
    method_name_key,
    plans_for,
    price_in,
    price_key,
    selected_plan,
    selected_price,
    selected_price_key,
)


def _price(prices: dict[str, str], key: str) -> str:
    return format_price(Decimal(prices[key]))


def _original_price(data: dict[str, Any]) -> str:
    # empty without a discount: the confirm text drops the line
    base = data.get("base_prices", {}).get(selected_price_key(data))
    if base is None or Decimal(base) <= selected_price(data):
        return ""
    return format_price(Decimal(base))


def _runner(dialog_manager: DialogManager, i18n: TranslatorHub) -> TranslatorRunner:
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    return get_translator(i18n, user)


def _purchase_type(dialog_manager: DialogManager) -> PurchaseType:
    return PurchaseType(dialog_manager.dialog_data["purchase_type"])


async def _renewed(
    dialog_manager: DialogManager, list_own_subscriptions: ListOwnSubscriptionsUseCase
) -> Optional[SubscriptionDto]:
    if _purchase_type(dialog_manager) is not PurchaseType.RENEW:
        return None
    return await _target(dialog_manager, list_own_subscriptions)


async def _target(
    dialog_manager: DialogManager, list_own_subscriptions: ListOwnSubscriptionsUseCase
) -> Optional[SubscriptionDto]:
    target_id = selected_subscription_id(dialog_manager)
    owned = await list_own_subscriptions(dialog_manager.middleware_data[USER_KEY])
    return next((s for s in owned if s.id == target_id), None)


def _catalog_plan_title(plan: CatalogPlanDto) -> TrustedHtml:
    return plan_title(plan.name, plan.icon_emoji_id, plan.icon_emoji_fallback)


def _plan_details(runner: TranslatorRunner, plan: CatalogPlanDto, period: str = "") -> TrustedHtml:
    return TrustedHtml(
        render_window_text(
            runner,
            "frg-purchase-plan",
            plan_name=_catalog_plan_title(plan),
            # its own blank line after it, gone with it when there is none; plain
            # text, trusted only so its premium-emoji markup renders
            description=TrustedHtml(f"{html.escape(plan.description)}\n")
            if plan.description
            else "",
            traffic_limit=plan.traffic_limit,
            device_limit=plan.device_limit,
            period=period,
        )
    )


def _plan_changed_notice(
    runner: TranslatorRunner, plan: CatalogPlanDto, renewed: Optional[SubscriptionDto]
) -> str:
    # a paid renewal moves the subscription to the plan's terms as sold now
    if renewed is None:
        return ""
    sold = renewed.plan_snapshot
    if (sold.traffic_limit, sold.device_limit, sold.traffic_limit_strategy) == (
        plan.traffic_limit,
        plan.device_limit,
        plan.traffic_limit_strategy,
    ):
        return ""
    return TrustedHtml(render_window_text(runner, "frg-purchase-plan-changed"))


def _discount_notice(runner: TranslatorRunner, percent: int, source: DiscountSource) -> str:
    if percent <= 0 or source is DiscountSource.NONE:
        return ""
    return TrustedHtml(render_window_text(runner, "frg-purchase-discount", percent=percent))


def _type_notice(
    runner: TranslatorRunner, purchase_type: PurchaseType, data: dict[str, Any]
) -> str:
    if purchase_type is PurchaseType.NEW:
        return ""
    if purchase_type is PurchaseType.RENEW:
        return TrustedHtml(
            render_window_text(runner, "frg-purchase-type-notice", purchase_type="RENEW")
        )
    # what the quote credited: an unlimited one's payment off the price, or days on a fixed term
    if data.get("change_credit"):
        return TrustedHtml(
            render_window_text(runner, "frg-purchase-change-unlimited-notice", kind="credit")
        )
    credit_days = data.get("change_credit_days", 0)
    if credit_days > 0:
        return TrustedHtml(
            render_window_text(
                runner,
                "frg-purchase-change-credit-days-notice",
                days=runner.get("time-unit.day", value=credit_days),
            )
        )
    return TrustedHtml(
        render_window_text(runner, "frg-purchase-change-unlimited-notice", kind="no_carry")
    )


def _duration_back_key(dialog_manager: DialogManager) -> str:
    # a renewal or a plan link has no plan list behind it: back leaves the purchase
    if (
        dialog_manager.dialog_data.get(PLAN_CODE_KEY) is not None
        or _purchase_type(dialog_manager) is PurchaseType.RENEW
    ):
        return "btn-back.general"
    return "btn-purchase.back-plans"


@inject
async def plan_getter(
    dialog_manager: DialogManager,
    list_active_plans: FromDishka[ListActivePlansUseCase],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    data = dialog_manager.dialog_data
    catalog = await list_active_plans(
        dialog_manager.middleware_data[USER_KEY], catalog_query(dialog_manager)
    )
    plans = plans_for(PurchaseType(data["purchase_type"]), catalog, data.get("current_plan_id"))
    return {
        "window_text": render_window_text(runner, "msg-purchase-plan"),
        "plans": [
            {
                "id": plan.id,
                # a custom emoji goes into the button's icon; a bare glyph has nowhere else to go
                "label": f"{plan.icon_emoji_fallback} {plan.name}"
                if plan.icon_emoji_fallback and not plan.icon_emoji_id
                else plan.name,
                "icon_id": plan.icon_emoji_id,
                "badge": plan.badge.value if plan.badge is not None else "",
            }
            for plan in plans
        ],
        "back_text": label_with_icon(runner, "btn-back.general"),
    }


@inject
async def duration_getter(
    dialog_manager: DialogManager,
    list_active_plans: FromDishka[ListActivePlansUseCase],
    list_own_subscriptions: FromDishka[ListOwnSubscriptionsUseCase],
    quote_checkout: FromDishka[QuoteCheckoutUseCase],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    catalog = await list_active_plans(user, catalog_query(dialog_manager))
    plan = selected_plan(catalog, dialog_manager.dialog_data)
    back_text = label_with_icon(runner, _duration_back_key(dialog_manager))
    if plan is None:
        # dropped from the catalog while the window stayed open
        return {
            "window_text": render_window_text(runner, "msg-window-gone"),
            "durations": [],
            "back_text": back_text,
        }
    renewed = await _renewed(dialog_manager, list_own_subscriptions)
    quote = checkout_quoter(user, dialog_manager, quote_checkout)
    currency = catalog.anchor_currency
    durations = []
    discount_notice = ""
    for duration in plan.durations:
        # the price checkout would charge, personal discounts included
        try:
            quoted = await quote(duration.days, currency)
            price = quoted.final_price
            discount_notice = discount_notice or _discount_notice(
                runner, quoted.discount_percent, quoted.discount_source
            )
        except AppError:
            price = price_in(duration, currency)
        durations.append(
            {
                "days": duration.days,
                "label": label_with_icon(
                    runner,
                    "btn-purchase.duration",
                    period=format_period(runner, duration.days),
                    price=format_price(price),
                    currency_symbol=currency.symbol,
                    is_free=int(price == 0),
                ),
            }
        )
    return {
        "window_text": render_window_text(
            runner,
            "msg-purchase-duration",
            plan_details=_plan_details(runner, plan),
            discount_notice=discount_notice,
            plan_changed_notice=_plan_changed_notice(runner, plan, renewed),
        ),
        "durations": durations,
        "back_text": back_text,
    }


@inject
async def method_getter(
    dialog_manager: DialogManager,
    list_active_plans: FromDishka[ListActivePlansUseCase],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    data = dialog_manager.dialog_data
    catalog = await list_active_plans(
        dialog_manager.middleware_data[USER_KEY], catalog_query(dialog_manager)
    )
    plan = selected_plan(catalog, data)
    return {
        "window_text": render_window_text(
            runner,
            "msg-purchase-method",
            plan_details=_plan_details(runner, plan, format_period(runner, data["duration_days"]))
            if plan is not None
            else "",
            discount_notice=_discount_notice(
                runner,
                data.get("discount_percent", 0),
                DiscountSource(data.get("discount_source", DiscountSource.NONE.value)),
            ),
        ),
        "methods": [
            {
                "id": method.get("id", method["gateway_type"]),
                "is_recommended": method.get("is_recommended", False),
                "label": label_with_icon(
                    runner,
                    "btn-purchase.method",
                    gateway=runner.get(
                        method.get("name_key") or f"gateway-name.{method['gateway_type']}"
                    ),
                    price=_price(data["prices"], price_key(method)),
                    currency_symbol=Currency(method["currency"]).symbol,
                    markup=Decimal(method.get("markup_percent", "0")),
                    min_amount=1 if method.get("min_amount") else 0,
                ),
            }
            for method in data.get("methods", [])
        ],
        "back_text": label_with_icon(runner, "btn-purchase.back-duration"),
    }


@inject
async def email_getter(
    dialog_manager: DialogManager, i18n: FromDishka[TranslatorHub], **kwargs: Any
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    return {
        "window_text": render_window_text(runner, "msg-purchase-email"),
        "back_text": label_with_icon(runner, "btn-back.general"),
    }


@inject
async def confirm_getter(
    dialog_manager: DialogManager,
    list_active_plans: FromDishka[ListActivePlansUseCase],
    list_own_subscriptions: FromDishka[ListOwnSubscriptionsUseCase],
    list_visible_legal_documents: FromDishka[ListVisibleLegalDocumentsUseCase],
    get_recurring_terms: FromDishka[GetCheckoutRecurringTermsUseCase],
    get_own_recurring_payment: FromDishka[GetOwnRecurringPaymentUseCase],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    data = dialog_manager.dialog_data
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    documents = await list_visible_legal_documents.execute(PurchaseChannel.BOT, user.language)
    terms_notice = (
        TrustedHtml(render_window_text(runner, "frg-purchase-terms-notice"))
        # paying accepts these; the auto-renewal terms only with their own consent
        if any(d.kind is not LegalDocumentKind.RECURRING_TERMS for d in documents)
        else ""
    )
    catalog = await list_active_plans(user, catalog_query(dialog_manager))
    plan = selected_plan(catalog, data)
    renewed = await _renewed(dialog_manager, list_own_subscriptions)
    purchase_type = _purchase_type(dialog_manager)
    # an empty value drops its line, as for a plan gone from the catalog
    traffic_limit: object = plan.traffic_limit if plan is not None else ""
    device_limit: object = plan.device_limit if plan is not None else ""
    terms = None
    prechecked = False
    if data.get("recurring_available") and plan is not None:
        try:
            offer = await get_recurring_terms(user, checkout_data(dialog_manager))
            terms, prechecked = offer.terms, offer.prechecked
        except AppError:
            terms = None
    previous = data.get(RECURRING_TERMS_KEY, {})
    if terms is None or previous.get("terms_id") != terms.terms_id:
        clear_recurring_choice(data)
    if terms is not None:
        data[RECURRING_TERMS_KEY] = terms.model_dump(mode="json")
        data["prices"][selected_price_key(data)] = str(terms.initial_amount)
        data.setdefault("base_prices", {})[selected_price_key(data)] = str(terms.amount_limit)
        if prechecked and not data.get(RECURRING_DECLINED_KEY):
            # the shop starts the box ticked: these terms, until the customer unticks it
            data.setdefault(RECURRING_ACCEPTED_KEY, terms.terms_id)
    accepted = bool(terms and data.get(RECURRING_ACCEPTED_KEY) == terms.terms_id)
    notices = [html.escape(terms.summary)] if terms else []
    if data.get("recurring_required") and selected_price(data) > 0:
        notices.append(render_window_text(runner, "frg-purchase-recurring-required"))
    if (
        renewed is not None
        and purchase_type in {PurchaseType.RENEW, PurchaseType.CHANGE}
        and not accepted
        and not data.get("recurring_required")
    ):
        current_recurring = await get_own_recurring_payment(
            user, GetOwnRecurringPaymentDto(subscription_id=renewed.id, channel=PurchaseChannel.BOT)
        )
        if current_recurring.enabled and not current_recurring.customer_disabled:
            key = (
                "frg-purchase-recurring-plan-change"
                if purchase_type is PurchaseType.CHANGE
                else "frg-purchase-recurring-preserved"
            )
            notices.append(render_window_text(runner, key))
    return {
        "window_text": render_window_text(
            runner,
            "msg-purchase-confirm",
            purchase_type=purchase_type.value,
            plan_name=plan_title(
                data["plan_name"], data.get("plan_icon_id"), data.get("plan_icon_fallback")
            ),
            traffic_limit=traffic_limit,
            device_limit=device_limit,
            period=format_period(runner, data["duration_days"]),
            price=_price(data["prices"], selected_price_key(data)),
            is_free=int(selected_price(data) == 0),
            original_price=_original_price(data),
            currency_symbol=Currency(data["currency"]).symbol,
            # a free order has no method to name: the line drops
            method=TrustedHtml(plain_to_html(runner.get(method_name_key(data))))
            if data["gateway_type"]
            else "",
            type_notice=_type_notice(runner, purchase_type, data),
            plan_changed_notice=_plan_changed_notice(runner, plan, renewed) if plan else "",
            terms_notice=terms_notice,
            # the summary, then each warning after a blank line
            recurring_notice=TrustedHtml("\n\n".join(notices)),
        ),
        "recurring_choices": [{"id": consent_callback_id(terms.terms_id)}] if terms else [],
        "recurring_on": terms is not None and not accepted,
        "recurring_off": accepted,
        "recurring_terms": terms is not None,
        "can_pay": not data.get("recurring_required", False)
        or accepted
        or selected_price(data) == 0,
        "recurring_on_text": label_with_icon(runner, "btn-recurring.consent-off"),
        "recurring_off_text": label_with_icon(runner, "btn-recurring.consent-on"),
        "recurring_terms_text": label_with_icon(runner, "btn-recurring.terms"),
        "pay_text": label_with_icon(runner, "btn-purchase.pay"),
        "back_text": label_with_icon(
            runner,
            "btn-purchase.back-duration"
            if data.get("method_skipped")
            else "btn-purchase.back-method",
        ),
    }


@inject
async def pay_getter(
    dialog_manager: DialogManager,
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    return {
        "window_text": render_window_text(runner, "msg-purchase-pay"),
        "payment_url": dialog_manager.dialog_data[PAYMENT_URL_KEY],
        "pay_text": label_with_icon(runner, "btn-purchase.go-to-payment"),
        "menu_text": label_with_icon(runner, "btn-purchase.menu"),
    }


@inject
async def link_choice_getter(
    dialog_manager: DialogManager,
    list_active_plans: FromDishka[ListActivePlansUseCase],
    list_own_subscriptions: FromDishka[ListOwnSubscriptionsUseCase],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    catalog = await list_active_plans(user, catalog_query(dialog_manager))
    plan = selected_plan(catalog, dialog_manager.dialog_data)
    owned = [
        s
        for s in await list_own_subscriptions(user)
        if plan is not None
        and plan.allow_renewal
        and s.plan_snapshot.plan_id == plan.id
        and not s.is_unlimited
    ]
    return {
        "window_text": render_window_text(
            runner, "msg-purchase-link-choice", plan_name=_catalog_plan_title(plan)
        )
        if plan is not None
        else render_window_text(runner, "msg-window-gone"),
        "subscriptions": [
            {
                "id": s.id,
                "label": label_with_icon(
                    runner,
                    "btn-purchase.link-renew",
                    subscription=(
                        f"{s.plan_snapshot.display_name(user.language)} — "
                        f"{format_expiry(runner, s.expire_at)}"
                    ),
                ),
            }
            for s in owned
        ],
        "new_text": label_with_icon(runner, "btn-purchase.link-new") if plan is not None else "",
        "has_plan": plan is not None,
        "menu_text": label_with_icon(runner, "btn-purchase.menu"),
    }


@inject
async def new_choice_getter(
    dialog_manager: DialogManager,
    list_own_subscriptions: FromDishka[ListOwnSubscriptionsUseCase],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    runner = _runner(dialog_manager, i18n)
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    target = dialog_manager.dialog_data.get(RENEW_TARGET_KEY)
    single = (
        next((s for s in await list_own_subscriptions(user) if s.id == target["id"]), None)
        if target
        else None
    )
    if single is None:
        return {
            "window_text": render_window_text(runner, "msg-purchase-new-choice"),
            "single": False,
            "renew_text": "",
            "confirm_text": label_with_icon(runner, "btn-purchase.confirm-new"),
            "cancel_text": label_with_icon(runner, "btn-purchase.cancel-new"),
        }
    return {
        "window_text": render_window_text(
            runner,
            "msg-purchase-renew-choice",
            plan_name=single.plan_snapshot.display_name(user.language),
        ),
        "single": True,
        "renew_text": label_with_icon(runner, "btn-purchase.renew-instead"),
        "confirm_text": label_with_icon(runner, "btn-purchase.buy-another"),
        "cancel_text": label_with_icon(runner, "btn-purchase.cancel-new"),
    }
