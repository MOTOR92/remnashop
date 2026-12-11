from decimal import Decimal, InvalidOperation
from typing import Any, Final, Literal, Mapping, NewType, Optional, Self, cast

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    SecretStr,
    ValidationError,
    model_validator,
)
from pydantic.config import JsonDict

from app.core.enums import Currency, PaymentGatewayType, PaymentMethodKind
from app.core.error_codes import ErrorCode
from app.core.exceptions import PaymentGatewayError

# digits as the admin typed them; a provider gets the exact text back
NumericStr = NewType("NumericStr", str)
# an https:// address the server calls, checked when saved
HttpsUrlStr = NewType("HttpsUrlStr", str)
# an amount in the gateway's own currency, as the admin typed it
AmountStr = NewType("AmountStr", str)
MIN_AMOUNT_KEY: Final[str] = "min_amount"
# a blank minimum, by the gateway's currency
DEFAULT_MIN_AMOUNTS: Final[dict[Currency, Decimal]] = {
    Currency.RUB: Decimal(1),
    Currency.XTR: Decimal(1),
    Currency.USD: Decimal("0.1"),
}
# json_schema_extra key: the boolean field a field sits under in the dashboard form
FIELD_GROUP_KEY: Final[str] = "group"
# json_schema_extra key on a group's switch: it means something only with every channel on
REQUIRES_ALL_CHANNELS_KEY: Final[str] = "requires_all_channels"
# json_schema_extra key: the switch that makes a field the model requires optional
REQUIRED_UNLESS_KEY: Final[str] = "required_unless"
_UNLESS_RELAY: Final[JsonDict] = {REQUIRED_UNLESS_KEY: "relay_enabled"}


def _grouped(
    switch: str, *, requires_all_channels: bool = False, required_unless: Optional[str] = None
) -> JsonDict:
    return {
        FIELD_GROUP_KEY: switch,
        REQUIRES_ALL_CHANNELS_KEY: requires_all_channels,
        REQUIRED_UNLESS_KEY: required_unless,
    }


# field metadata read by the dashboard catalog: hide the field while another one holds this value
HIDDEN_WHEN_KEY: Final[str] = "hidden_when"
# json_schema_extra key: a comma-separated pick from these options, in the admin's order
ORDERED_OPTIONS_KEY: Final[str] = "ordered_options"
# the YooKassa payment page with every method on it, as one entry of the method list
YOOKASSA_ALL_METHODS: Final[str] = "ALL"
_YOOKASSA_METHOD_OPTIONS: Final[list[JsonValue]] = [
    *(kind.value for kind in PaymentMethodKind),
    YOOKASSA_ALL_METHODS,
]


class GatewaySettings(BaseModel):
    """A gateway's dashboard fields; the dashboard catalog is built from them."""

    model_config = ConfigDict(frozen=True)

    # smallest order the gateway takes; blank: DEFAULT_MIN_AMOUNTS
    min_amount: Optional[AmountStr] = None

    @property
    def splits_channels(self) -> bool:
        """The bot and the cabinet pay into different shops."""
        return False

    @classmethod
    def from_values(cls, values: dict[str, str]) -> Self:
        # a blank field is an unset one
        present = {key: value for key, value in values.items() if value.strip()}
        try:
            return cls.model_validate(present)
        except ValidationError as error:
            missing = ", ".join(str(e["loc"][0]) for e in error.errors() if e["loc"])
            raise PaymentGatewayError(
                f"{cls.__name__}: invalid or missing setting(s) {missing}"
            ) from None


def gateway_min_amount(values: Mapping[str, str], currency: Currency) -> Decimal:
    """The smallest order the gateway takes, in its currency: the stored one or the default."""
    raw = values.get(MIN_AMOUNT_KEY, "").strip()
    try:
        amount = Decimal(raw) if raw else DEFAULT_MIN_AMOUNTS[currency]
    except InvalidOperation:
        return DEFAULT_MIN_AMOUNTS[currency]
    # a legacy import copies settings unchecked: NaN would fail every checkout
    return amount if amount.is_finite() and amount > 0 else DEFAULT_MIN_AMOUNTS[currency]


def gateway_defaults(currency: Currency) -> dict[str, str]:
    """What a blank field stands for, for the dashboard to show."""
    return {MIN_AMOUNT_KEY: str(DEFAULT_MIN_AMOUNTS[currency])}


class TelegramStarsSettings(GatewaySettings):
    require_paid_purchase: bool = False


YooKassaPaymentMode = Literal["single", "recurring", "both"]


def yookassa_payment_mode(values: dict[str, Any]) -> YooKassaPaymentMode:
    mode = values.get("payment_mode")
    if mode is not None:
        return (
            cast(YooKassaPaymentMode, mode) if mode in {"single", "recurring", "both"} else "single"
        )
    return "single"


def yookassa_payment_methods(values: Mapping[str, Any]) -> list[Optional[PaymentMethodKind]]:
    """The methods offered as separate rows, in order; None is the full payment page."""
    methods: list[Optional[PaymentMethodKind]] = []
    for raw in str(values.get("payment_methods") or "").split(","):
        if raw == YOOKASSA_ALL_METHODS:
            method: Optional[PaymentMethodKind] = None
        elif raw in PaymentMethodKind.__members__:
            method = PaymentMethodKind(raw)
        else:
            continue
        if method not in methods:
            methods.append(method)
    return methods


def markup_method(
    gateway_type: PaymentGatewayType, method: Optional[PaymentMethodKind]
) -> Optional[PaymentMethodKind]:
    """The markup row an order uses: YooKassa's method, or the gateway as a whole."""
    return method if gateway_type is PaymentGatewayType.YOOKASSA else None


def yookassa_recurring_enabled(values: dict[str, Any]) -> bool:
    return yookassa_payment_mode(values) != "single"


def yookassa_recurring_required(values: dict[str, Any]) -> bool:
    return yookassa_payment_mode(values) == "recurring"


def yookassa_recurring_prechecked(values: dict[str, Any]) -> bool:
    return (
        yookassa_recurring_enabled(values) and values.get("recurring_consent_prechecked") == "true"
    )


# auto-renewal timings a shop may tune: default, minimum, maximum
RECURRING_TIMINGS: Final[dict[str, tuple[int, int, int]]] = {
    "recurring_lead_hours": (24, 0, 24),
    "recurring_retry_minutes": (5, 1, 60),
    "recurring_max_overdue_hours": (96, 1, 168),
    "recurring_notice_lead_hours": (48, 0, 168),
}


def recurring_timing(values: Mapping[str, Any], key: str) -> int:
    """A timing in effect: the stored value within its bounds, or the default."""
    default, low, high = RECURRING_TIMINGS[key]
    raw = values.get(key)
    try:
        number = int(str(raw).strip()) if raw not in (None, "") else default
    except ValueError:
        number = default
    return min(max(number, low), high)


def recurring_notice_precedes_charge(values: Mapping[str, Any]) -> bool:
    # a notice later than the charge would arrive with the money already gone
    return recurring_timing(values, "recurring_notice_lead_hours") >= recurring_timing(
        values, "recurring_lead_hours"
    )


def _recurring_timing() -> Any:
    return Field(default=None, json_schema_extra={HIDDEN_WHEN_KEY: ["payment_mode", "single"]})


class YooKassaSettings(GatewaySettings):
    # the Telegram shop (bot and Mini App), and the cabinet's too without a shop of its own
    shop_id: Optional[str] = Field(None, json_schema_extra=_UNLESS_RELAY)
    api_key: Optional[SecretStr] = Field(None, json_schema_extra=_UNLESS_RELAY)
    vat_code: Optional[NumericStr] = None
    verify_ip: bool = True
    cabinet_shop_enabled: bool = Field(
        False, json_schema_extra=_grouped("cabinet_shop_enabled", requires_all_channels=True)
    )
    cabinet_shop_id: Optional[str] = Field(
        None, json_schema_extra=_grouped("cabinet_shop_enabled", required_unless="relay_enabled")
    )
    cabinet_api_key: Optional[SecretStr] = Field(
        None, json_schema_extra=_grouped("cabinet_shop_enabled", required_unless="relay_enabled")
    )
    # every channel goes through one paygate relay, which holds its shop's key
    relay_enabled: bool = Field(False, json_schema_extra=_grouped("relay_enabled"))
    # not run through the SSRF guard: fake-IP DNS, common on these servers, resolves
    # public hosts to 198.18.x; only an admin with GATEWAYS_UPDATE sets it
    relay_url: Optional[HttpsUrlStr] = Field(None, json_schema_extra=_grouped("relay_enabled"))
    relay_ingress_secret: Optional[SecretStr] = Field(
        None, json_schema_extra=_grouped("relay_enabled")
    )
    relay_forward_secret: Optional[SecretStr] = Field(
        None, json_schema_extra=_grouped("relay_enabled")
    )
    payment_mode: YooKassaPaymentMode = "single"
    # empty: one row, the full payment page
    payment_methods: Optional[str] = Field(
        None, json_schema_extra={ORDERED_OPTIONS_KEY: _YOOKASSA_METHOD_OPTIONS}
    )
    # the shop's call: the customer still sees the box and may untick it
    recurring_consent_prechecked: bool = Field(
        False, json_schema_extra={HIDDEN_WHEN_KEY: ["payment_mode", "single"]}
    )
    recurring_lead_hours: Optional[NumericStr] = _recurring_timing()
    recurring_retry_minutes: Optional[NumericStr] = _recurring_timing()
    recurring_max_overdue_hours: Optional[NumericStr] = _recurring_timing()
    recurring_notice_lead_hours: Optional[NumericStr] = _recurring_timing()

    @property
    def splits_channels(self) -> bool:
        return self.cabinet_shop_enabled and not self.relay_enabled

    @property
    def recurring_enabled(self) -> bool:
        return self.payment_mode != "single"

    @model_validator(mode="after")
    def _require_active_fields(self) -> Self:
        if self.relay_enabled:
            required: tuple[str, ...] = (
                "relay_url",
                "relay_ingress_secret",
                "relay_forward_secret",
            )
        elif self.cabinet_shop_enabled:
            required = ("shop_id", "api_key", "cabinet_shop_id", "cabinet_api_key")
        else:
            required = ("shop_id", "api_key")
        missing = ", ".join(name for name in required if getattr(self, name) is None)
        if missing:
            raise PaymentGatewayError(
                f"{type(self).__name__}: invalid or missing setting(s) {missing}"
            )
        # orders are told apart by shop id; one shop for both channels is the switch off
        # the relay ignores both shops, so their ids may be blank there
        if (
            not self.relay_enabled
            and self.cabinet_shop_enabled
            and self.cabinet_shop_id == self.shop_id
        ):
            raise PaymentGatewayError(
                f"{type(self).__name__}: the cabinet shop is the main one",
                code=ErrorCode.GATEWAY_SHOP_DUPLICATE,
            )
        return self


class YooMoneySettings(GatewaySettings):
    wallet_id: str
    secret_key: SecretStr
    access_token: Optional[SecretStr] = None


class CryptomusSettings(GatewaySettings):
    merchant_id: str
    api_key: SecretStr
    currency: Optional[str] = None


class HeleketSettings(CryptomusSettings):
    # api.heleket.com doesn't resolve from some hosts; blank keeps it.
    # No SSRF guard: only an admin with GATEWAYS_UPDATE sets it
    api_url: Optional[HttpsUrlStr] = None


class CryptoPaySettings(GatewaySettings):
    api_key: SecretStr
    currency: Optional[str] = None


class FreeKassaSettings(GatewaySettings):
    shop_id: NumericStr
    api_key: SecretStr
    secret_word_2: SecretStr
    payment_system_id: NumericStr


class MulenPaySettings(GatewaySettings):
    api_key: SecretStr
    secret_key: SecretStr
    shop_id: NumericStr
    vat_code: Optional[NumericStr] = None


class PayMasterSettings(GatewaySettings):
    merchant_id: str
    api_key: SecretStr


class PlategaSettings(GatewaySettings):
    merchant_id: str
    api_key: SecretStr
    payment_method: Optional[NumericStr] = None


class RobokassaSettings(GatewaySettings):
    merchant_login: str
    password1: SecretStr
    password2: SecretStr


class UrlPaySettings(GatewaySettings):
    shop_id: NumericStr
    api_key: SecretStr
    secret_key: SecretStr
    vat_code: Optional[NumericStr] = None


class WataSettings(GatewaySettings):
    api_key: SecretStr
    currency: Optional[str] = None


class ValutixSettings(GatewaySettings):
    api_key: SecretStr
    service_id: Optional[NumericStr] = None
    currency: Optional[str] = None

    @property
    def token(self) -> SecretStr:
        return self.api_key


class RollyPaySettings(GatewaySettings):
    api_key: SecretStr
    signing_secret: SecretStr


class AntilopaySettings(GatewaySettings):
    secret_id: str
    private_key: SecretStr
    public_key: SecretStr
    project_id: str


class PaypalychSettings(GatewaySettings):
    api_token: SecretStr
    shop_id: str
    currency: Optional[str] = None


class RioPaySettings(GatewaySettings):
    api_token: SecretStr
    service_id: Optional[NumericStr] = None
    currency: Optional[str] = None

    @property
    def token(self) -> SecretStr:
        return self.api_token


class AuraPaySettings(GatewaySettings):
    api_key: SecretStr
    shop_id: str
    secret_key: SecretStr


class SeverPaySettings(GatewaySettings):
    mid: NumericStr
    token: SecretStr
    currency: Optional[str] = None


class LavaSettings(GatewaySettings):
    shop_id: str
    secret_key: SecretStr
    webhook_secret: SecretStr


class CloudPaymentsSettings(GatewaySettings):
    public_id: str
    api_secret: SecretStr
    currency: Optional[str] = None


class PayPearSettings(GatewaySettings):
    shop_id: str
    secret_key: SecretStr
    currency: Optional[str] = None


class Pay2328Settings(GatewaySettings):
    project_uuid: str
    api_key: SecretStr
    currency: Optional[str] = None


class CisPaySettings(GatewaySettings):
    shop_id: str
    api_key: SecretStr
    currency: Optional[str] = None


class ReCryptoSettings(GatewaySettings):
    api_key: SecretStr
    callback_secret: SecretStr


GATEWAY_SETTINGS: Final[dict[PaymentGatewayType, type[GatewaySettings]]] = {
    PaymentGatewayType.TELEGRAM_STARS: TelegramStarsSettings,
    PaymentGatewayType.YOOKASSA: YooKassaSettings,
    PaymentGatewayType.YOOMONEY: YooMoneySettings,
    PaymentGatewayType.CRYPTOMUS: CryptomusSettings,
    PaymentGatewayType.HELEKET: HeleketSettings,
    PaymentGatewayType.CRYPTOPAY: CryptoPaySettings,
    PaymentGatewayType.FREEKASSA: FreeKassaSettings,
    PaymentGatewayType.MULENPAY: MulenPaySettings,
    PaymentGatewayType.PAYMASTER: PayMasterSettings,
    PaymentGatewayType.PLATEGA: PlategaSettings,
    PaymentGatewayType.ROBOKASSA: RobokassaSettings,
    PaymentGatewayType.URLPAY: UrlPaySettings,
    PaymentGatewayType.WATA: WataSettings,
    PaymentGatewayType.VALUTIX: ValutixSettings,
    PaymentGatewayType.ROLLYPAY: RollyPaySettings,
    PaymentGatewayType.ANTILOPAY: AntilopaySettings,
    PaymentGatewayType.PAYPALYCH: PaypalychSettings,
    PaymentGatewayType.RIOPAY: RioPaySettings,
    PaymentGatewayType.AURAPAY: AuraPaySettings,
    PaymentGatewayType.SEVERPAY: SeverPaySettings,
    PaymentGatewayType.LAVA: LavaSettings,
    PaymentGatewayType.CLOUDPAYMENTS: CloudPaymentsSettings,
    PaymentGatewayType.PAYPEAR: PayPearSettings,
    PaymentGatewayType.CISPAY: CisPaySettings,
    PaymentGatewayType.PAY_2328: Pay2328Settings,
    PaymentGatewayType.RECRYPTO: ReCryptoSettings,
}
