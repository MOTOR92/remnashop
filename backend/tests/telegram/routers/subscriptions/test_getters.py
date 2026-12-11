from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Optional
from unittest.mock import AsyncMock, MagicMock

import pytest

import app.telegram.routers.subscriptions.getters as getters
import app.telegram.routers.subscriptions.handlers as handlers
from app.core.constants import USER_KEY
from app.core.enums import Locale, SubscriptionStatus
from app.modules.dialogs import catalog
from app.modules.dialogs.flows.menu import register_menu_metadata
from app.modules.recurring_payments import (
    RecurringPaymentStateDto,
)
from app.modules.settings import CabinetAuthSettingsDto
from app.modules.subscriptions import DeviceDto
from app.telegram.dialogs.context import (
    SELECTED_SUBSCRIPTION_KEY,
    build_condition_data,
    menu_flags,
    selected_subscription_id,
)
from app.telegram.dialogs.rendering import UNAVAILABLE_BUTTONS_KEY, label_with_icon
from app.telegram.routers.subscriptions.dialog import subscription_card
from app.telegram.routers.subscriptions.getters import (
    DEVICE_HAS_NAME_KEY,
    DEVICE_TITLE_KEY,
    _auto_renew_block,
    device_confirm_delete_getter,
    device_getter,
)
from app.telegram.routers.subscriptions.handlers import (
    AUTO_RENEW_CONFIRM_OFF_KEY,
    SELECTED_HWID_KEY,
)
from tests.seeded_translations import seeded_hub


@pytest.fixture(autouse=True)
def _menu_catalog():
    catalog._reset_for_tests()
    register_menu_metadata()
    yield
    catalog._reset_for_tests()


def _user() -> MagicMock:
    user = MagicMock(
        id=1,
        telegram_id=42,
        points=0,
        bonus_days=0,
        language=Locale.EN,
        personal_discount=0,
        purchase_discount=0,
        loyalty_discount=0,
    )
    user.name = "Test"
    return user


def _subscription(id: int, url: str) -> MagicMock:
    return MagicMock(
        id=id,
        url=url,
        status=SubscriptionStatus.ACTIVE,
        customer_status=SubscriptionStatus.ACTIVE,
        effective_device_limit=1,
    )


async def test_condition_data_uses_the_selected_subscription() -> None:
    first = _subscription(1, "https://a")
    second = _subscription(2, "https://b")
    active = [first, second]
    trial = AsyncMock(return_value=MagicMock(is_trial_available=False, plan=None))

    data = await build_condition_data(
        _user(), active, trial, MagicMock(), cabinet_url="", selected_id=2
    )

    assert data["connect_url"] == "https://b"
    assert data["subscriptions_count"] == 2


async def test_condition_data_without_a_selection_uses_the_first_subscription() -> None:
    active = [_subscription(1, "https://a"), _subscription(2, "https://b")]
    trial = AsyncMock(return_value=MagicMock(is_trial_available=False, plan=None))

    data = await build_condition_data(_user(), active, trial, MagicMock(), cabinet_url="")

    assert data["connect_url"] == "https://a"


async def test_condition_data_without_a_selection_links_the_first_working_subscription() -> None:
    limited = _subscription(1, "https://a")
    limited.status = limited.customer_status = SubscriptionStatus.LIMITED
    active = [limited, _subscription(2, "https://b"), _subscription(3, "")]
    trial = AsyncMock(return_value=MagicMock(is_trial_available=False, plan=None))

    data = await build_condition_data(_user(), active, trial, MagicMock(), cabinet_url="")

    assert data["connect_url"] == "https://b"
    assert data["connectable_count"] == 1


async def test_condition_data_for_a_gone_selection_has_no_subscription() -> None:
    # falling back to another subscription would put its connect link on this card
    active = [_subscription(1, "https://a")]
    trial = AsyncMock(return_value=MagicMock(is_trial_available=False, plan=None))

    data = await build_condition_data(
        _user(), active, trial, MagicMock(), cabinet_url="", selected_id=9
    )

    assert data["subscription"] is None
    assert data["connect_url"] == ""
    assert data["has_device_limit"] is False


def test_selected_id_prefers_dialog_data_over_start_data() -> None:
    manager = MagicMock(
        dialog_data={SELECTED_SUBSCRIPTION_KEY: 8}, start_data={SELECTED_SUBSCRIPTION_KEY: 7}
    )
    assert selected_subscription_id(manager) == 8


def test_selected_id_falls_back_to_start_data() -> None:
    manager = MagicMock(dialog_data={}, start_data={SELECTED_SUBSCRIPTION_KEY: 7})
    assert selected_subscription_id(manager) == 7


def test_selected_id_is_none_without_a_selection() -> None:
    assert selected_subscription_id(MagicMock(dialog_data={}, start_data=None)) is None


def _settings(max_active: Optional[int], referral_enabled: bool) -> tuple[MagicMock, MagicMock]:
    shop = MagicMock()
    shop.system = AsyncMock(return_value=MagicMock(max_active_subscriptions=max_active))
    referral = MagicMock()
    referral.system = AsyncMock(return_value=MagicMock(enabled=referral_enabled))
    return shop, referral


@pytest.mark.parametrize(
    ("max_active", "paid", "trials", "expected"),
    [(None, 5, 0, True), (3, 2, 0, True), (3, 3, 0, False), (1, 0, 1, True)],
)
async def test_menu_flags_can_purchase_below_the_cap(
    max_active: Optional[int], paid: int, trials: int, expected: bool
) -> None:
    shop, referral = _settings(max_active, referral_enabled=True)
    active = [MagicMock(is_trial=False)] * paid + [MagicMock(is_trial=True)] * trials

    can_purchase, referral_enabled, single = await menu_flags(active, shop, referral)

    assert can_purchase is expected
    assert referral_enabled is True
    assert single is (max_active == 1)


async def test_device_confirm_getter_routes_message_text_through_resolve_variable_kwargs(
    monkeypatch,
) -> None:
    # a saved { $name } in msg-menu-devices-confirm-delete must resolve to its
    # default, so the getter supplies every registered catalog variable
    assert "user_name" in catalog.variable_keys()

    dialog_manager = MagicMock()
    dialog_manager.middleware_data = {
        USER_KEY: MagicMock(
            id=1, language=Locale.EN, personal_discount=0, purchase_discount=0, loyalty_discount=0
        )
    }

    async def _fake_render(*args, **kwargs):
        return []

    monkeypatch.setattr(
        "app.telegram.routers.subscriptions.getters.render_dialog_buttons", _fake_render
    )

    captured_kwargs: dict[str, object] = {}

    def _fake_get(key: str, **kwargs: object) -> str:
        captured_kwargs.update(kwargs)
        return key

    i18n = MagicMock()
    i18n.get_translator_by_locale.return_value = MagicMock(get=_fake_get)

    data = await device_confirm_delete_getter.__dishka_orig_func__(
        dialog_manager=dialog_manager,
        i18n=i18n,
        dialog_config_cache=MagicMock(),
    )

    assert "user_name" in captured_kwargs
    # with_window_banner reads the text from window_text
    assert "window_text" in data


@pytest.mark.parametrize(
    ("cabinet_url", "methods", "visible", "webapp"),
    [
        ("https://cab", {"telegram_enabled": True}, True, True),
        ("https://cab", {"telegram_oauth_enabled": True}, True, False),
        ("https://cab", {"telegram_deeplink_enabled": True}, True, False),
        ("https://cab", {"google_enabled": True}, True, False),
        ("https://cab", {"yandex_enabled": True}, True, False),
        ("https://cab", {"email_enabled": True}, True, False),
        ("https://cab", {}, False, False),
        ("", {"telegram_enabled": True}, False, False),
    ],
)
async def test_cabinet_button_needs_a_sign_in_method(
    cabinet_url: str, methods: dict[str, bool], visible: bool, webapp: bool
) -> None:
    trial = AsyncMock(return_value=MagicMock(is_trial_available=False, plan=None))
    cabinet_auth = MagicMock()
    cabinet_auth.system = AsyncMock(return_value=CabinetAuthSettingsDto(id=1, **methods))

    data = await build_condition_data(_user(), [], trial, cabinet_auth, cabinet_url=cabinet_url)

    assert catalog.get_condition("cabinet_available")(data) is visible
    assert data["cabinet_webapp"] is webapp


async def test_a_trial_is_not_offered_to_an_owner_of_a_subscription() -> None:
    offered = AsyncMock(
        return_value=MagicMock(
            is_trial_available=True, plan=MagicMock(), is_free=True, currency=None
        )
    )

    newcomer = await build_condition_data(_user(), [], offered, MagicMock(), cabinet_url="")
    # an expired subscription is not in `active`, and still counts
    owner = await build_condition_data(
        _user(), [], offered, MagicMock(), cabinet_url="", owned_count=1
    )

    assert newcomer["trial_available"] is True
    assert owner["trial_available"] is False
    assert owner["trial_paid_available"] is False
    assert owner["subscriptions_count"] == 1


@pytest.mark.parametrize(
    ("enabled", "current", "accepted", "expected"),
    [
        (False, "Current terms before consent", None, "Current terms before consent"),
        (True, "Changed terms", "Accepted terms", "Accepted terms"),
        (False, None, "Accepted paused terms", "Accepted paused terms"),
    ],
)
async def test_subscription_terms_can_be_read_before_enabling_and_while_paused(
    monkeypatch,
    enabled,
    current,
    accepted,
    expected,
):
    manager = MagicMock()
    manager.middleware_data = {USER_KEY: _user()}
    manager.dialog_data = {SELECTED_SUBSCRIPTION_KEY: 7}
    manager.start_data = {}
    state = SimpleNamespace(
        enabled=enabled,
        terms=SimpleNamespace(text=current) if current else None,
        accepted_terms=SimpleNamespace(text=accepted) if accepted else None,
    )
    hub = MagicMock()
    hub.get_translator_by_locale.return_value = MagicMock(get=lambda key, **kwargs: key)
    sent = AsyncMock()
    monkeypatch.setattr(handlers, "send_recurring_terms", sent)
    await handlers.on_auto_renew_terms.__dishka_orig_func__(
        AsyncMock(),
        MagicMock(),
        manager,
        get_own_recurring_payment=AsyncMock(return_value=state),
        list_visible_legal_documents=None,
        i18n=hub,
        redis=None,
    )
    assert sent.await_args.args[5] == expected


def test_retry_notice_shows_the_reason_and_actual_next_attempt():
    hub = seeded_hub(Locale.RU)
    state = RecurringPaymentStateDto(
        subscription_id=1,
        enabled=True,
        available=True,
        retrying=True,
        next_retry_at=datetime(2026, 11, 15, 13, 0, tzinfo=timezone.utc),
        amount_limit=Decimal("500"),
        currency="RUB",
        duration_days=30,
        last_error="insufficient_funds",
    )
    text = _auto_renew_block(state, hub.get_translator_by_locale(Locale.RU.value))
    assert "Автоплатёж не прошёл" in text
    assert "недостаточно средств" in text
    assert "15.11.2026 13:00." in text
    assert "продлить подписку вручную" in text


async def test_paused_subscription_keeps_the_withdrawal_button(monkeypatch):
    user = _user()
    subscription = _subscription(7, "https://example.test/subscription")
    subscription.expire_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    subscription.grace_until = None
    manager = MagicMock()
    manager.middleware_data = {USER_KEY: user}
    manager.dialog_data = {SELECTED_SUBSCRIPTION_KEY: subscription.id}
    manager.start_data = {}
    state = RecurringPaymentStateDto(
        subscription_id=subscription.id,
        enabled=False,
        available=False,
        can_disable=True,
        paused=True,
        last_error="payment_status_unknown",
    )
    monkeypatch.setattr(
        getters, "build_condition_data", AsyncMock(return_value={"subscription": subscription})
    )
    monkeypatch.setattr(getters, "window_banner", AsyncMock(return_value=None))
    monkeypatch.setattr(getters, "render_dialog_buttons", AsyncMock(return_value=[]))
    monkeypatch.setattr(getters, "render_window_text", lambda *args, **kwargs: "Subscription")
    hub = seeded_hub(Locale.EN)
    result = await getters.subscription_card_getter.__dishka_orig_func__(
        manager,
        config=MagicMock(),
        get_banner=AsyncMock(),
        list_own_subscriptions=AsyncMock(return_value=[subscription]),
        get_available_trial=AsyncMock(),
        get_cabinet_auth_settings=AsyncMock(),
        i18n=hub,
        dialog_config_cache=MagicMock(),
        get_own_recurring_payment=AsyncMock(return_value=state),
        list_visible_legal_documents=None,
    )
    assert result["auto_renew_off"] is True and result["auto_renew_on"] is False
    runner = hub.get_translator_by_locale(Locale.EN.value)
    assert result["auto_renew_text"].text == label_with_icon(runner, "btn-recurring.disable").text


@pytest.mark.parametrize("can_disable", [True, False])
async def test_the_card_asks_to_keep_auto_renewal_before_turning_it_off(monkeypatch, can_disable):
    user = _user()
    subscription = _subscription(7, "https://example.test/subscription")
    subscription.expire_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    subscription.grace_until = None
    manager = MagicMock()
    manager.middleware_data = {USER_KEY: user}
    manager.dialog_data = {
        SELECTED_SUBSCRIPTION_KEY: subscription.id,
        AUTO_RENEW_CONFIRM_OFF_KEY: True,
    }
    manager.start_data = {}
    state = RecurringPaymentStateDto(
        subscription_id=subscription.id, enabled=True, available=True, can_disable=can_disable
    )
    rendered: list[str] = []
    monkeypatch.setattr(
        getters, "build_condition_data", AsyncMock(return_value={"subscription": subscription})
    )
    monkeypatch.setattr(getters, "window_banner", AsyncMock(return_value=None))
    monkeypatch.setattr(getters, "render_dialog_buttons", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        getters, "render_window_text", lambda runner, key, **kwargs: rendered.append(key) or key
    )
    hub = seeded_hub(Locale.EN)
    result = await getters.subscription_card_getter.__dishka_orig_func__(
        manager,
        config=MagicMock(),
        get_banner=AsyncMock(),
        list_own_subscriptions=AsyncMock(return_value=[subscription]),
        get_available_trial=AsyncMock(),
        get_cabinet_auth_settings=AsyncMock(),
        i18n=hub,
        dialog_config_cache=MagicMock(),
        get_own_recurring_payment=AsyncMock(return_value=state),
    )
    assert result["auto_renew_confirm_off"] is can_disable
    assert result["auto_renew_off"] is False
    assert ("frg-subscription-recurring-keep" in rendered) is can_disable
    # nothing left to turn off: the question is dropped
    assert (AUTO_RENEW_CONFIRM_OFF_KEY in manager.dialog_data) is can_disable


async def test_a_card_with_auto_renewal_off_draws_its_enable_button(monkeypatch):
    user = _user()
    subscription = _subscription(7, "https://example.test/subscription")
    subscription.expire_at = datetime(2026, 12, 1, tzinfo=timezone.utc)
    subscription.grace_until = None
    manager = MagicMock()
    manager.middleware_data = {USER_KEY: user}
    manager.dialog_data = {SELECTED_SUBSCRIPTION_KEY: subscription.id}
    manager.start_data = {}
    manager.is_preview.return_value = False
    manager.current_context.return_value.stack_id = ""
    manager.current_context.return_value.id = "test"
    terms = MagicMock(terms_id="a" * 64, summary="Terms summary")
    state = RecurringPaymentStateDto(
        subscription_id=subscription.id,
        enabled=False,
        available=True,
        customer_disabled=True,
        terms=terms,
    )
    monkeypatch.setattr(
        getters, "build_condition_data", AsyncMock(return_value={"subscription": subscription})
    )
    monkeypatch.setattr(getters, "window_banner", AsyncMock(return_value=None))
    monkeypatch.setattr(getters, "render_dialog_buttons", AsyncMock(return_value=[]))
    monkeypatch.setattr(getters, "render_window_text", lambda *args, **kwargs: "Subscription")
    hub = seeded_hub(Locale.EN)
    data = await getters.subscription_card_getter.__dishka_orig_func__(
        manager,
        config=MagicMock(),
        get_banner=AsyncMock(),
        list_own_subscriptions=AsyncMock(return_value=[subscription]),
        get_available_trial=AsyncMock(),
        get_cabinet_auth_settings=AsyncMock(),
        i18n=hub,
        dialog_config_cache=MagicMock(),
        get_own_recurring_payment=AsyncMock(return_value=state),
    )
    # the enable button sits in a ListGroup: it must still read the window's data
    keyboard = await subscription_card.render_kbd(data, manager)
    labels = [button.text for row in keyboard.inline_keyboard for button in row]
    assert data["auto_renew_text"].text in labels


def test_withdrawal_during_a_sent_payment_says_the_payment_may_complete() -> None:
    hub = seeded_hub(Locale.EN)
    state = RecurringPaymentStateDto(
        subscription_id=7,
        enabled=False,
        available=True,
        customer_disabled=True,
        payment_pending=True,
        payment_in_flight=True,
        amount_limit=Decimal("500"),
        currency="RUB",
        duration_days=30,
    )
    text = _auto_renew_block(state, hub.get_translator_by_locale(Locale.EN.value))
    assert "won't cancel this payment" in text


def _device(hwid: str, name: Optional[str]) -> DeviceDto:
    return DeviceDto(
        hwid=hwid,
        name=name,
        platform="iOS",
        os_version="18.1",
        device_model="iPhone 15",
        app="Happ 2.1.0",
        user_agent="Happ/2.1.0/ios",
        created_at=datetime(2026, 11, 12, tzinfo=timezone.utc),
        last_fetched_at=datetime(2026, 11, 20, tzinfo=timezone.utc),
    )


async def _render_device(
    monkeypatch: pytest.MonkeyPatch,
    devices: list[DeviceDto],
    *,
    single_reset: bool = True,
) -> tuple[dict[str, Any], dict[str, object], dict[str, Any]]:
    monkeypatch.setattr(
        "app.telegram.routers.subscriptions.getters.render_dialog_buttons",
        AsyncMock(return_value=[]),
    )
    rendered: dict[str, object] = {}

    def _fake_get(key: str, **kwargs: object) -> str:
        if key == "msg-menu-device":
            rendered.update(kwargs)
        return key

    i18n = MagicMock()
    i18n.get_translator_by_locale.return_value = MagicMock(get=_fake_get)
    dialog_manager = MagicMock()
    dialog_manager.middleware_data = {USER_KEY: _user()}
    dialog_manager.dialog_data = {SELECTED_SUBSCRIPTION_KEY: 7, SELECTED_HWID_KEY: "hw"}
    shop = MagicMock(device_single_reset_enabled=single_reset)

    data = await device_getter.__dishka_orig_func__(
        dialog_manager=dialog_manager,
        list_devices=AsyncMock(return_value=devices),
        get_shop_settings=MagicMock(system=AsyncMock(return_value=shop)),
        i18n=i18n,
        dialog_config_cache=MagicMock(),
    )
    return data, rendered, dialog_manager.dialog_data


async def test_device_card_titles_a_named_device_and_keeps_its_model(monkeypatch) -> None:
    data, rendered, dialog_data = await _render_device(monkeypatch, [_device("hw", "Mine")])

    assert (rendered["device_name"], rendered["device_model"]) == ("Mine", "iPhone 15")
    assert (rendered["device_system"], rendered["device_app"]) == ("iOS 18.1", "Happ 2.1.0")
    assert (dialog_data[DEVICE_TITLE_KEY], dialog_data[DEVICE_HAS_NAME_KEY]) == ("Mine", True)
    assert data[UNAVAILABLE_BUTTONS_KEY] == set()


async def test_device_card_without_a_name_is_titled_by_the_model(monkeypatch) -> None:
    data, rendered, _ = await _render_device(monkeypatch, [_device("hw", None)], single_reset=False)

    # the model already is the title, not repeated below it
    assert rendered["device_name"] == "iPhone 15"
    assert rendered["device_model"] != "iPhone 15"
    assert data[UNAVAILABLE_BUTTONS_KEY] == {"menu.device_confirm_delete"}


async def test_device_card_of_a_removed_device_leaves_only_back(monkeypatch) -> None:
    data, rendered, _ = await _render_device(monkeypatch, [_device("other", None)])

    assert rendered == {}
    assert data[UNAVAILABLE_BUTTONS_KEY] == {"menu.device_rename", "menu.device_confirm_delete"}
