from dataclasses import replace
from decimal import Decimal
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest
from remnapy.enums import TrafficLimitStrategy

from app.core.constants import ICON_ID_KEY_SUFFIX, USER_KEY
from app.core.enums import Currency, DiscountSource, Locale
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.recurring_payments.dto import CheckoutRecurringTermsDto
from app.modules.subscriptions import PlanCatalogDto, SubscriptionDto
from app.telegram.dialogs.context import SELECTED_SUBSCRIPTION_KEY
from app.telegram.dialogs.rendering import plan_title
from app.telegram.routers.purchase.getters import (
    _plan_details,
    confirm_getter,
    duration_getter,
    method_getter,
    plan_getter,
)
from tests.telegram.routers.purchase.test_handlers import _plan


def _get(key: str, **kwargs: Any) -> str:
    if key.endswith(ICON_ID_KEY_SUFFIX):
        return ""  # no premium icons: the glyph rides in the label
    return f"{key}{kwargs}" if kwargs else key


def _manager(dialog_data: dict) -> MagicMock:
    manager = MagicMock()
    manager.middleware_data = {USER_KEY: MagicMock(id=1, language=Locale.EN)}
    manager.dialog_data = dialog_data
    return manager


def _i18n() -> MagicMock:
    i18n = MagicMock()
    i18n.get_translator_by_locale.return_value = MagicMock(get=_get)
    return i18n


async def test_plan_list_hides_the_current_plan_on_change() -> None:
    catalog = PlanCatalogDto(plans=[_plan(id=10), _plan(id=11)], anchor_currency=Currency.RUB)

    data = await plan_getter.__dishka_orig_func__(
        _manager({"purchase_type": "CHANGE", "current_plan_id": 10}),
        list_active_plans=AsyncMock(return_value=catalog),
        i18n=_i18n(),
    )

    assert data["plans"] == [{"id": 11, "label": "Plan 11", "icon_id": None, "badge": ""}]


def _quote(price: str, percent: int = 0, source: DiscountSource = DiscountSource.NONE) -> AsyncMock:
    return AsyncMock(
        return_value=MagicMock(
            final_price=Decimal(price), discount_percent=percent, discount_source=source
        )
    )


async def _durations(
    dialog_data: dict, catalog: PlanCatalogDto, quote: AsyncMock, owned: Optional[list] = None
) -> dict:
    return await duration_getter.__dishka_orig_func__(
        _manager(dialog_data),
        list_active_plans=AsyncMock(return_value=catalog),
        list_own_subscriptions=AsyncMock(return_value=owned or []),
        quote_checkout=quote,
        i18n=_i18n(),
    )


async def test_duration_labels_carry_the_quoted_price_and_the_period() -> None:
    catalog = PlanCatalogDto(plans=[_plan(id=10)], anchor_currency=Currency.USD)

    data = await _durations(
        {"plan_id": 10, "purchase_type": "NEW"},
        catalog,
        _quote("2.25", 10, DiscountSource.PERSONAL),
    )

    [duration] = data["durations"]
    assert duration["days"] == 30
    # the glyph from the icon key precedes the label
    assert duration["label"].text.endswith(
        " "
        + _get(
            "btn-purchase.duration",
            period=_get("time-unit.month", value=1),
            price="2.25",
            currency_symbol="$",
            is_free=0,
        )
    )
    assert "frg-purchase-discount" in data["window_text"]
    assert "'percent': 10" in data["window_text"]
    assert data["back_text"].text.endswith(" btn-purchase.back-plans")


async def test_a_free_duration_is_labelled_free() -> None:
    catalog = PlanCatalogDto(plans=[_plan(id=10)], anchor_currency=Currency.USD)

    data = await _durations({"plan_id": 10, "purchase_type": "NEW"}, catalog, _quote("0"))

    assert "'is_free': 1" in data["durations"][0]["label"].text


async def test_duration_falls_back_to_the_list_price_when_the_quote_fails() -> None:
    catalog = PlanCatalogDto(plans=[_plan(id=10)], anchor_currency=Currency.USD)
    quote = AsyncMock(side_effect=ValidationError("x", code=ErrorCode.PLAN_NOT_FOUND))

    data = await _durations({"plan_id": 10, "purchase_type": "NEW"}, catalog, quote)

    assert "'price': '2.50'" in data["durations"][0]["label"].text
    assert "frg-purchase-discount" not in data["window_text"]


async def test_renewal_shows_the_plans_limits_and_notes_its_edit() -> None:
    catalog = PlanCatalogDto(plans=[_plan(id=10)], anchor_currency=Currency.USD)
    renewed = MagicMock(
        id=3,
        plan_snapshot=MagicMock(
            traffic_limit=50, device_limit=2, traffic_limit_strategy=TrafficLimitStrategy.NO_RESET
        ),
    )

    data = await _durations(
        {"plan_id": 10, "purchase_type": "RENEW", SELECTED_SUBSCRIPTION_KEY: 3},
        catalog,
        _quote("2.5"),
        [renewed],
    )

    # the plan's own limits: a paid renewal moves the subscription to them
    assert "'traffic_limit': 0" in data["window_text"]
    assert "frg-purchase-plan-changed" in data["window_text"]
    assert data["back_text"].text.endswith(" btn-back.general")


async def test_renewal_of_an_unedited_plan_has_no_note() -> None:
    catalog = PlanCatalogDto(plans=[_plan(id=10)], anchor_currency=Currency.USD)
    renewed = MagicMock(
        id=3,
        plan_snapshot=MagicMock(
            traffic_limit=0, device_limit=0, traffic_limit_strategy=TrafficLimitStrategy.NO_RESET
        ),
    )

    data = await _durations(
        {"plan_id": 10, "purchase_type": "RENEW", SELECTED_SUBSCRIPTION_KEY: 3},
        catalog,
        _quote("2.5"),
        [renewed],
    )

    assert "frg-purchase-plan-changed" not in data["window_text"]


async def test_duration_window_of_a_gone_plan_says_so() -> None:
    catalog = PlanCatalogDto(plans=[], anchor_currency=Currency.RUB)

    data = await _durations({"plan_id": 10, "purchase_type": "NEW"}, catalog, _quote("1"))

    assert data["durations"] == []
    assert data["window_text"] == "msg-window-gone"


_PRICED = {
    "plan_id": 10,
    "purchase_type": "NEW",
    "duration_days": 30,
    # keyed by the method row: a payment method markup prices each row on its own
    "prices": {
        "YOOKASSA": "199",
        "YOOKASSA.SBP": "199",
        "TELEGRAM_STARS": "100",
        "CRYPTOMUS": "2.5",
    },
    "methods": [
        {"gateway_type": "YOOKASSA", "currency": "RUB"},
        {"gateway_type": "TELEGRAM_STARS", "currency": "XTR"},
    ],
}
_CATALOG = PlanCatalogDto(plans=[_plan(id=10)], anchor_currency=Currency.RUB)


async def test_method_labels_price_in_each_method_currency() -> None:
    data = await method_getter.__dishka_orig_func__(
        _manager(dict(_PRICED)),
        list_active_plans=AsyncMock(return_value=_CATALOG),
        i18n=_i18n(),
    )

    assert [(m["id"], m["label"].text) for m in data["methods"]] == [
        (
            "YOOKASSA",
            "btn-purchase.method-icon "
            + _get(
                "btn-purchase.method",
                gateway="gateway-name.YOOKASSA",
                price="199",
                currency_symbol="₽",
                markup=Decimal("0"),
                min_amount=0,
            ),
        ),
        (
            "TELEGRAM_STARS",
            "btn-purchase.method-icon "
            + _get(
                "btn-purchase.method",
                gateway="gateway-name.TELEGRAM_STARS",
                price="100",
                currency_symbol="★",
                markup=Decimal("0"),
                min_amount=0,
            ),
        ),
    ]
    assert "frg-purchase-plan" in data["window_text"]
    assert data["back_text"].text.endswith(" btn-purchase.back-duration")


async def _confirm(
    dialog_data: dict,
    owned: Optional[list[SubscriptionDto]] = None,
    i18n: Optional[MagicMock] = None,
) -> dict:
    # the chosen row's price; these tests pick rows named after their gateway
    dialog_data = {"price_key": dialog_data.get("gateway_type") or "", **dialog_data}
    return await confirm_getter.__dishka_orig_func__(
        _manager(dialog_data),
        list_active_plans=AsyncMock(return_value=_CATALOG),
        list_own_subscriptions=AsyncMock(return_value=owned or []),
        list_visible_legal_documents=MagicMock(execute=AsyncMock(return_value=[])),
        get_own_recurring_payment=AsyncMock(),
        get_recurring_terms=AsyncMock(return_value=CheckoutRecurringTermsDto(terms=None)),
        i18n=i18n or _i18n(),
    )


async def test_confirm_shows_the_chosen_method_price() -> None:
    data = await _confirm(
        {**_PRICED, "plan_name": "Plan 10", "currency": "USD", "gateway_type": "CRYPTOMUS"}
    )

    text = data["window_text"]
    assert "'purchase_type': 'NEW'" in text
    assert "'price': '2.50'" in text
    assert "'method': 'gateway-name.CRYPTOMUS'" in text
    assert "frg-purchase-type-notice" not in text
    assert data["back_text"].text.endswith(" btn-purchase.back-method")


_CHANGE: dict = {
    **_PRICED,
    "purchase_type": "CHANGE",
    "plan_name": "Plan 10",
    "currency": "RUB",
    "gateway_type": "YOOKASSA",
    "method_skipped": True,
}


async def test_confirm_of_a_change_shows_the_days_it_credits() -> None:
    data = await _confirm({**_CHANGE, "change_credit_days": 109})

    text = data["window_text"]
    assert "frg-purchase-change-credit-days-notice" in text
    assert "109" in text
    assert data["back_text"].text.endswith(" btn-purchase.back-duration")


@pytest.mark.parametrize(
    ("quoted", "kind"),
    [
        ({"change_credit": True, "change_credit_days": 0}, "credit"),
        ({"change_credit": False, "change_credit_days": 0}, "no_carry"),
        ({}, "no_carry"),
    ],
)
async def test_confirm_of_a_change_without_credit_days_says_what_carries_over(
    quoted: dict, kind: str
) -> None:
    data = await _confirm({**_CHANGE, **quoted})

    assert f"frg-purchase-change-unlimited-notice{{'kind': '{kind}'}}" in data["window_text"]
    assert "frg-purchase-change-credit-days-notice" not in data["window_text"]
    assert "frg-purchase-type-notice" not in data["window_text"]


async def test_plan_buttons_carry_the_custom_emoji_or_lead_with_the_glyph() -> None:
    with_emoji = replace(
        _plan(id=10), icon_emoji_id="5429613693287578957", icon_emoji_fallback="📦"
    )
    glyph_only = replace(_plan(id=11), icon_emoji_fallback="⭐")
    catalog = PlanCatalogDto(plans=[with_emoji, glyph_only], anchor_currency=Currency.RUB)

    data = await plan_getter.__dishka_orig_func__(
        _manager({"purchase_type": "NEW"}),
        list_active_plans=AsyncMock(return_value=catalog),
        i18n=_i18n(),
    )

    assert data["plans"] == [
        {"id": 10, "label": "Plan 10", "icon_id": "5429613693287578957", "badge": ""},
        {"id": 11, "label": "⭐ Plan 11", "icon_id": None, "badge": ""},
    ]


def test_plan_title_renders_the_icon_before_an_escaped_name() -> None:
    assert plan_title("A<B", "123", "📦") == '<tg-emoji emoji-id="123">📦</tg-emoji> A&lt;B'
    assert plan_title("A<B", None, "⭐") == "⭐ A&lt;B"
    assert plan_title("A<B", None, None) == "A&lt;B"


def test_plan_description_renders_premium_emoji_and_escapes_html() -> None:
    plan = replace(_plan(id=1), description="[\U0001f525](emoji:42) <b>fast</b>")
    runner = MagicMock(get=lambda key, **kwargs: kwargs["description"])

    assert _plan_details(runner, plan) == (
        '<tg-emoji emoji-id="42">\U0001f525</tg-emoji> &lt;b&gt;fast&lt;/b&gt;\n'
    )


async def test_method_labels_name_each_yookassa_method() -> None:
    priced = {
        **_PRICED,
        "methods": [
            {
                "id": "YOOKASSA.SBP",
                "gateway_type": "YOOKASSA",
                "payment_method": "SBP",
                "name_key": "gateway-method-name.SBP",
                "currency": "RUB",
            },
            {
                "id": "YOOKASSA",
                "gateway_type": "YOOKASSA",
                "payment_method": None,
                "name_key": "gateway-method-name.ALL",
                "currency": "RUB",
            },
        ],
    }
    data = await method_getter.__dishka_orig_func__(
        _manager(priced), list_active_plans=AsyncMock(return_value=_CATALOG), i18n=_i18n()
    )

    assert [m["id"] for m in data["methods"]] == ["YOOKASSA.SBP", "YOOKASSA"]
    assert "gateway-method-name.SBP" in data["methods"][0]["label"].text
    assert "gateway-method-name.ALL" in data["methods"][1]["label"].text


async def test_confirm_names_the_chosen_yookassa_method() -> None:
    data = await _confirm(
        {
            **_PRICED,
            "plan_name": "Plan 10",
            "currency": "RUB",
            "gateway_type": "YOOKASSA",
            "method_name_key": "gateway-method-name.SBP",
        }
    )

    assert "'method': 'gateway-method-name.SBP'" in data["window_text"]


async def test_confirm_shows_a_premium_emoji_in_the_method_name() -> None:
    def get(key: str, **kwargs: Any) -> str:
        if key == "gateway-method-name.SBP":
            return "[💳](emoji:5425004029442798024)СБП"
        return _get(key, **kwargs)

    i18n = MagicMock()
    i18n.get_translator_by_locale.return_value = MagicMock(get=get)
    data = await _confirm(
        {
            **_PRICED,
            "plan_name": "Plan 10",
            "currency": "RUB",
            "gateway_type": "YOOKASSA",
            "method_name_key": "gateway-method-name.SBP",
        },
        i18n=i18n,
    )

    assert '<tg-emoji emoji-id="5425004029442798024">💳</tg-emoji>СБП' in data["window_text"]


async def test_method_getter_passes_is_recommended() -> None:
    # a method saved before the flag existed has no key at all
    priced = {
        **_PRICED,
        "methods": [
            {"gateway_type": "YOOKASSA", "currency": "RUB", "is_recommended": True},
            {"gateway_type": "TELEGRAM_STARS", "currency": "XTR"},
        ],
    }
    data = await method_getter.__dishka_orig_func__(
        _manager(priced), list_active_plans=AsyncMock(return_value=_CATALOG), i18n=_i18n()
    )

    assert [m["is_recommended"] for m in data["methods"]] == [True, False]


async def test_method_labels_price_each_yookassa_method_on_its_own() -> None:
    priced = {
        **_PRICED,
        "prices": {"YOOKASSA.SBP": "199", "YOOKASSA.BANK_CARD": "205.97"},
        "methods": [
            {"id": "YOOKASSA.SBP", "gateway_type": "YOOKASSA", "currency": "RUB"},
            {
                "id": "YOOKASSA.BANK_CARD",
                "gateway_type": "YOOKASSA",
                "currency": "RUB",
                "markup_percent": "3.5",
            },
        ],
    }
    data = await method_getter.__dishka_orig_func__(
        _manager(priced), list_active_plans=AsyncMock(return_value=_CATALOG), i18n=_i18n()
    )

    assert "'price': '199'" in data["methods"][0]["label"].text
    assert "'price': '205.97'" in data["methods"][1]["label"].text
    assert "'markup': Decimal('0')" in data["methods"][0]["label"].text
    assert "'markup': Decimal('3.5')" in data["methods"][1]["label"].text


async def test_method_label_marks_the_minimum_payment() -> None:
    priced = {
        **_PRICED,
        "prices": {"YOOKASSA.SBP": "199"},
        "methods": [
            {
                "id": "YOOKASSA.SBP",
                "gateway_type": "YOOKASSA",
                "currency": "RUB",
                "markup_percent": "3.5",
                "min_amount": True,
            },
        ],
    }
    data = await method_getter.__dishka_orig_func__(
        _manager(priced), list_active_plans=AsyncMock(return_value=_CATALOG), i18n=_i18n()
    )

    assert "'min_amount': 1" in data["methods"][0]["label"].text
