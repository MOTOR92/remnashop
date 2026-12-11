import pytest

from app.core.enums import PaymentGatewayType, PaymentMethodKind
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.gateways.field_catalog import (
    GATEWAY_FIELD_CATALOG,
    GatewayFieldKind,
    gateway_flags,
    gateway_values,
    is_gateway_configured,
    validate_gateway_field_keys,
    validate_gateway_field_values,
)
from app.modules.gateways.gateway_settings import (
    YooKassaSettings,
    yookassa_payment_methods,
    yookassa_recurring_enabled,
    yookassa_recurring_required,
)


def test_all_gateway_types_have_a_catalog_entry() -> None:
    assert set(GATEWAY_FIELD_CATALOG) == set(PaymentGatewayType)


def test_telegram_stars_has_only_an_optional_flag_and_is_always_configured() -> None:
    fields = GATEWAY_FIELD_CATALOG[PaymentGatewayType.TELEGRAM_STARS]
    assert [(f.key, f.required) for f in fields] == [
        ("min_amount", False),
        ("require_paid_purchase", False),
    ]
    assert is_gateway_configured(PaymentGatewayType.TELEGRAM_STARS, {})


def test_is_gateway_configured_false_when_required_field_missing() -> None:
    assert not is_gateway_configured(PaymentGatewayType.YOOKASSA, {"shop_id": "123"})


def test_is_gateway_configured_true_when_required_fields_present() -> None:
    assert is_gateway_configured(
        PaymentGatewayType.YOOKASSA, {"shop_id": "123", "api_key": "secret"}
    )


def test_is_gateway_configured_ignores_optional_fields() -> None:
    assert is_gateway_configured(
        PaymentGatewayType.YOOKASSA, {"shop_id": "123", "api_key": "secret", "vat_code": ""}
    )


def test_is_gateway_configured_treats_blank_required_field_as_missing() -> None:
    assert not is_gateway_configured(
        PaymentGatewayType.YOOKASSA, {"shop_id": "123", "api_key": "   "}
    )


def test_validate_gateway_field_keys_accepts_known_keys() -> None:
    validate_gateway_field_keys(PaymentGatewayType.YOOKASSA, {"shop_id": "123"})  # does not raise


def test_validate_gateway_field_keys_rejects_unknown_key() -> None:
    with pytest.raises(ValidationError):
        validate_gateway_field_keys(PaymentGatewayType.YOOKASSA, {"bogus_field": "x"})


def test_platega_payment_method_is_optional() -> None:
    assert is_gateway_configured(PaymentGatewayType.PLATEGA, {"merchant_id": "m1", "api_key": "k1"})


def test_validate_gateway_field_values_accepts_a_known_currency() -> None:
    validate_gateway_field_values(  # does not raise
        PaymentGatewayType.CRYPTOMUS, {"currency": "RUB"}
    )


def test_validate_gateway_field_values_accepts_lowercase_currency() -> None:
    validate_gateway_field_values(  # does not raise
        PaymentGatewayType.CRYPTOMUS, {"currency": "usd"}
    )


def test_validate_gateway_field_values_rejects_an_unknown_currency() -> None:
    with pytest.raises(ValidationError):
        validate_gateway_field_values(PaymentGatewayType.CRYPTOMUS, {"currency": "EUR"})


def test_validate_gateway_field_values_rejects_stars_currency() -> None:
    with pytest.raises(ValidationError):
        validate_gateway_field_values(PaymentGatewayType.CRYPTOMUS, {"currency": "XTR"})


def test_validate_gateway_field_values_ignores_an_absent_currency() -> None:
    validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"shop_id": "1"})  # does not raise


def test_paypalych_signs_with_the_api_token_only() -> None:
    keys = {spec.key for spec in GATEWAY_FIELD_CATALOG[PaymentGatewayType.PAYPALYCH]}
    assert keys == {"api_token", "shop_id", "currency", "min_amount"}


def test_customer_email_and_ip_are_not_gateway_settings() -> None:
    for specs in GATEWAY_FIELD_CATALOG.values():
        keys = {spec.key for spec in specs}
        assert not keys & {"customer", "customer_email", "customer_ip"}


def test_riopay_and_valutix_take_an_optional_service_id() -> None:
    for gateway_type in (PaymentGatewayType.RIOPAY, PaymentGatewayType.VALUTIX):
        specs = {spec.key: spec for spec in GATEWAY_FIELD_CATALOG[gateway_type]}
        assert specs["service_id"].required is False
    riopay_keys = {spec.key for spec in GATEWAY_FIELD_CATALOG[PaymentGatewayType.RIOPAY]}
    assert "webhook_secret" not in riopay_keys


def test_yoomoney_access_token_is_optional() -> None:
    specs = {spec.key: spec for spec in GATEWAY_FIELD_CATALOG[PaymentGatewayType.YOOMONEY]}
    assert specs["access_token"].required is False


def test_rub_only_gateways_have_no_currency_field() -> None:
    for gateway_type in (
        PaymentGatewayType.AURAPAY,
        PaymentGatewayType.LAVA,
        PaymentGatewayType.ANTILOPAY,
        PaymentGatewayType.ROLLYPAY,
    ):
        keys = {spec.key for spec in GATEWAY_FIELD_CATALOG[gateway_type]}
        assert "currency" not in keys


def test_yookassa_verify_ip_defaults_on_and_reads_back() -> None:
    assert gateway_flags(PaymentGatewayType.YOOKASSA, {})["verify_ip"] is True
    assert gateway_flags(PaymentGatewayType.YOOKASSA, {"verify_ip": "false"})["verify_ip"] is False
    assert gateway_flags(PaymentGatewayType.ROBOKASSA, {}) == {}


def test_validate_gateway_field_values_rejects_a_non_boolean_flag() -> None:
    validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"verify_ip": "false"})
    with pytest.raises(ValidationError):
        validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"verify_ip": "no"})


@pytest.mark.parametrize(
    ("mode", "enabled", "required"),
    [
        ("single", False, False),
        ("recurring", True, True),
        ("both", True, False),
    ],
)
def test_yookassa_payment_mode_has_explicit_catalog_options_and_safe_flags(mode, enabled, required):
    specs = {item.key: item for item in GATEWAY_FIELD_CATALOG[PaymentGatewayType.YOOKASSA]}
    assert specs["payment_mode"].kind.value == "choice"
    assert specs["payment_mode"].options == ("single", "recurring", "both")
    assert "recurring_enabled" not in specs
    validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"payment_mode": mode})
    values = {"payment_mode": mode}
    assert yookassa_recurring_enabled(values) is enabled
    assert yookassa_recurring_required(values) is required
    assert gateway_values(PaymentGatewayType.YOOKASSA, values)["payment_mode"] == mode
    settings = YooKassaSettings.from_values(
        {"shop_id": "1", "api_key": "key", "payment_mode": mode}
    )
    assert settings.payment_mode == mode and settings.recurring_enabled is enabled


def test_yookassa_payment_mode_rejects_unknown_choice():
    with pytest.raises(ValidationError):
        validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"payment_mode": "automatic"})


def test_recurring_timing_outside_its_bounds_is_rejected() -> None:
    with pytest.raises(ValidationError) as error:
        validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"recurring_lead_hours": "100"})
    assert error.value.code == ErrorCode.GATEWAY_FIELD_OUT_OF_RANGE


def test_recurring_timing_within_its_bounds_is_accepted() -> None:
    validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"recurring_lead_hours": "1"})


def test_gateway_values_read_back_settings_but_never_secrets() -> None:
    stored = {
        "shop_id": "1000",
        "api_key": "live-secret",
        "recurring_lead_hours": "1",
        "verify_ip": "false",
    }
    values = gateway_values(PaymentGatewayType.YOOKASSA, stored)
    assert values["shop_id"] == "1000" and values["recurring_lead_hours"] == "1"
    # an unset choice reads as its default, a boolean stays in flags
    assert values["payment_mode"] == "single" and "verify_ip" not in values
    assert "live-secret" not in values.values() and "api_key" not in values


def test_yookassa_recurring_settings_are_hidden_in_single_payment_mode() -> None:
    fields = {f.key: f for f in GATEWAY_FIELD_CATALOG[PaymentGatewayType.YOOKASSA]}
    hidden = {key for key, f in fields.items() if f.hidden_when == ("payment_mode", "single")}
    assert hidden == {
        "recurring_lead_hours",
        "recurring_retry_minutes",
        "recurring_max_overdue_hours",
        "recurring_notice_lead_hours",
        "recurring_consent_prechecked",
    }
    assert fields["recurring_consent_prechecked"].default == "false"
    assert fields["payment_mode"].hidden_when is None


def test_recurring_timings_read_back_their_defaults_until_set() -> None:
    values = gateway_values(PaymentGatewayType.YOOKASSA, {"recurring_retry_minutes": "10"})
    assert values["recurring_lead_hours"] == "24"
    assert values["recurring_notice_lead_hours"] == "48"
    assert values["recurring_max_overdue_hours"] == "96"
    assert values["recurring_retry_minutes"] == "10"


def test_yookassa_payment_methods_keep_their_order() -> None:
    assert yookassa_payment_methods({"payment_methods": "SBP,BANK_CARD,ALL"}) == [
        PaymentMethodKind.SBP,
        PaymentMethodKind.BANK_CARD,
        None,
    ]


@pytest.mark.parametrize("values", [{}, {"payment_methods": ""}])
def test_yookassa_without_payment_methods_is_an_empty_list(values: dict[str, str]) -> None:
    assert yookassa_payment_methods(values) == []


def test_yookassa_payment_methods_skip_unknown_and_repeated() -> None:
    assert yookassa_payment_methods({"payment_methods": "SBP,FOO,SBP"}) == [PaymentMethodKind.SBP]


def test_yookassa_payment_methods_field_is_an_ordered_choice() -> None:
    field = next(
        f for f in GATEWAY_FIELD_CATALOG[PaymentGatewayType.YOOKASSA] if f.key == "payment_methods"
    )
    assert field.kind is GatewayFieldKind.ORDERED_CHOICES
    assert not field.required
    assert set(field.options) == {kind.value for kind in PaymentMethodKind} | {"ALL"}
    assert len(field.options) == 7


def test_yookassa_payment_methods_read_back() -> None:
    values = gateway_values(PaymentGatewayType.YOOKASSA, {"payment_methods": "SBP,ALL"})
    assert values["payment_methods"] == "SBP,ALL"


@pytest.mark.parametrize("raw", ["SBP,FOO", "SBP,SBP", "SBP,"])
def test_yookassa_payment_methods_reject_unknown_or_repeated(raw: str) -> None:
    with pytest.raises(ValidationError) as error:
        validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"payment_methods": raw})
    assert error.value.code == ErrorCode.GATEWAY_FIELD_INVALID_CHOICE


@pytest.mark.parametrize("raw", ["", "ALL", "TPAY,ALFA_PAY,YOO_MONEY,SBERPAY"])
def test_yookassa_payment_methods_accept_known(raw: str) -> None:
    validate_gateway_field_values(PaymentGatewayType.YOOKASSA, {"payment_methods": raw})
