import re
from datetime import datetime
from typing import Annotated, Final, Optional
from uuid import UUID
from zoneinfo import available_timezones

from pydantic import BaseModel, EmailStr, Field, HttpUrl, field_validator, model_validator
from remnapy.enums import TrafficLimitStrategy

from app.core.constants import (
    EXPIRY_DISABLE_MAX_DAYS,
    INT32_MAX,
    INT64_MAX,
    PANEL_TAG_MAX_LENGTH,
    PANEL_TAG_PATTERN,
)
from app.core.dto import ResponseModel
from app.core.enums import AccessMode, CaptchaMode, CaptchaProvider, SmtpSecurity

_COMMAND_PATTERN: Final[re.Pattern[str]] = re.compile(r"^[a-z0-9_]{1,32}$")
# a Telegram username as typed: "name", "@name", "t.me/name" or "https://t.me/name";
# "?direct" (a channel's direct messages) is kept with the name
_TELEGRAM_USERNAME: Final[re.Pattern[str]] = re.compile(
    r"^(?:@|(?:https?://)?t\.me/)?([A-Za-z0-9_]{4,32})/?(\?direct)?$"
)
# no control characters (a line break above all): it lands in an email header
_HEADER_TEXT: Final[str] = r"^[^\x00-\x1f\x7f]*$"
# what the Bot API puts before a channel's own id
_CHANNEL_ID_PREFIX: Final[str] = "-100"
# the channel button opens Telegram: a public @name or a t.me/+ invite, on any of its link domains
_TELEGRAM_LINK_HOSTS: Final[frozenset[str]] = frozenset({"t.me", "telegram.me", "telegram.dog"})


class BotSettingsResponse(ResponseModel):
    is_configured: bool
    is_proxy_configured: bool
    drop_pending_updates: bool
    remove_reply_keyboard: bool


class SetBotProxyRequest(BaseModel):
    proxy_url: str = Field(min_length=1)


class BotStatusResponse(ResponseModel):
    is_configured: bool
    is_running: bool
    webhook_url: Optional[str]
    pending_update_count: int
    error: Optional[str]


class UpdateBotSettingsRequest(BaseModel):
    token: Optional[str] = Field(default=None, min_length=1)
    drop_pending_updates: Optional[bool] = None
    remove_reply_keyboard: Optional[bool] = None


MAX_ACTIVE_SUBSCRIPTIONS_LIMIT: Final[int] = 10
MAX_RESET_COOLDOWN_HOURS: Final[int] = 9999


class ShopSettingsResponse(ResponseModel):
    max_active_subscriptions: Optional[int]
    device_single_reset_enabled: bool
    device_single_reset_cooldown_hours: int
    device_all_reset_enabled: bool
    device_all_reset_cooldown_hours: int
    link_reset_enabled: bool
    link_reset_cooldown_hours: int
    referral_reset_enabled: bool
    referral_reset_cooldown_hours: int
    support_telegram: Optional[str]
    support_url: Optional[str]
    payment_email: Optional[str]
    plan_change_credit_enabled: bool
    plan_change_traffic_cap_enabled: bool
    timezone: str


class ShopTimezoneResponse(ResponseModel):
    timezone: str


class UpdateShopSettingsRequest(BaseModel):
    max_active_subscriptions: Optional[int] = Field(
        default=None, ge=1, le=MAX_ACTIVE_SUBSCRIPTIONS_LIMIT
    )
    device_single_reset_enabled: Optional[bool] = None
    device_single_reset_cooldown_hours: Optional[int] = Field(
        default=None, ge=0, le=MAX_RESET_COOLDOWN_HOURS
    )
    device_all_reset_enabled: Optional[bool] = None
    device_all_reset_cooldown_hours: Optional[int] = Field(
        default=None, ge=0, le=MAX_RESET_COOLDOWN_HOURS
    )
    link_reset_enabled: Optional[bool] = None
    link_reset_cooldown_hours: Optional[int] = Field(
        default=None, ge=0, le=MAX_RESET_COOLDOWN_HOURS
    )
    referral_reset_enabled: Optional[bool] = None
    referral_reset_cooldown_hours: Optional[int] = Field(
        default=None, ge=0, le=MAX_RESET_COOLDOWN_HOURS
    )
    # null or "" clears either
    support_telegram: Optional[str] = None
    support_url: Optional[str] = Field(default=None, pattern=r"^https://.+", max_length=512)
    payment_email: Optional[EmailStr] = None
    plan_change_credit_enabled: Optional[bool] = None
    plan_change_traffic_cap_enabled: Optional[bool] = None
    timezone: Optional[str] = Field(default=None, max_length=64)

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value: Optional[str]) -> str:
        if value is None or value not in available_timezones():
            raise ValueError("timezone must be an IANA time zone")
        return value

    @field_validator("max_active_subscriptions", mode="before")
    @classmethod
    def zero_is_unlimited(cls, value: object) -> object:
        return None if value == 0 else value

    @field_validator("support_telegram", "support_url", "payment_email", mode="before")
    @classmethod
    def blank_is_unset(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    @field_validator("support_telegram")
    @classmethod
    def telegram_username(cls, value: Optional[str]) -> Optional[str]:
        if value is None:
            return None
        match = _TELEGRAM_USERNAME.match(value.strip())
        if match is None:
            raise ValueError("support_telegram must be a Telegram username or a t.me link")
        return match.group(1) + (match.group(2) or "")

    @model_validator(mode="after")
    def non_nullable_fields(self) -> "UpdateShopSettingsRequest":
        nullable = {"max_active_subscriptions", "support_telegram", "support_url", "payment_email"}
        for name in self.model_fields_set - nullable:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class GraceSettingsResponse(ResponseModel):
    enabled: bool
    traffic_grace_enabled: bool = False
    internal_squads: list[UUID]
    external_squad: Optional[UUID]
    traffic_limit_mb: int
    traffic_limit_strategy: TrafficLimitStrategy
    tag: Optional[str]
    duration_days: int
    expiry_disable_enabled: bool
    expiry_disable_after_days: int
    expiry_disable_warn_days: int


class UpdateGraceSettingsRequest(BaseModel):
    enabled: Optional[bool] = None
    traffic_grace_enabled: Optional[bool] = None
    internal_squads: Optional[list[UUID]] = None
    external_squad: Optional[UUID] = None
    traffic_limit_mb: Optional[int] = Field(default=None, le=INT32_MAX)
    traffic_limit_strategy: Optional[TrafficLimitStrategy] = None
    tag: Optional[str] = Field(
        default=None, max_length=PANEL_TAG_MAX_LENGTH, pattern=PANEL_TAG_PATTERN
    )
    duration_days: Optional[int] = Field(default=None, le=INT32_MAX)
    expiry_disable_enabled: Optional[bool] = None
    expiry_disable_after_days: Optional[int] = Field(default=None, le=EXPIRY_DISABLE_MAX_DAYS)
    expiry_disable_warn_days: Optional[int] = Field(default=None, le=EXPIRY_DISABLE_MAX_DAYS)

    @model_validator(mode="after")
    def non_nullable_fields(self) -> "UpdateGraceSettingsRequest":
        nullable = {"external_squad", "tag"}
        for name in self.model_fields_set - nullable:
            if getattr(self, name) is None:
                raise ValueError(f"{name} cannot be null")
        return self


class BotCommandRequest(BaseModel):
    command: str = Field(pattern=_COMMAND_PATTERN.pattern)
    enabled: bool


class BotCommandResponse(ResponseModel):
    command: str
    enabled: bool


class UpdateBotCommandsRequest(BaseModel):
    commands: list[BotCommandRequest]

    @model_validator(mode="after")
    def validate_unique_commands(self) -> "UpdateBotCommandsRequest":
        names = [item.command for item in self.commands]
        if len(names) != len(set(names)):
            raise ValueError("Command names must be unique")
        return self


class BotCommandsResponse(ResponseModel):
    commands: list[BotCommandResponse]


class UpdateBotCommandsResponse(BotCommandsResponse):
    telegram_sync_failed: bool


class BotLogsResponse(ResponseModel):
    lines: list[str]


class OAuthSettingsResponse(ResponseModel):
    is_github_configured: bool
    github_enabled: bool
    is_telegram_configured: bool
    telegram_enabled: bool
    is_google_configured: bool
    is_yandex_configured: bool
    is_oidc_configured: bool
    oidc_enabled: bool
    oidc_display_name: Optional[str] = None
    password_login_enabled: bool
    is_passkey_configured: bool
    passkey_enabled: bool
    passkey_rp_id: Optional[str] = None
    passkey_origin: Optional[str] = None


class UpdateOAuthSettingsRequest(BaseModel):
    github_client_id: Optional[str] = Field(default=None, min_length=1)
    github_client_secret: Optional[str] = Field(default=None, min_length=1)
    github_enabled: Optional[bool] = None
    telegram_client_id: Optional[str] = Field(default=None, min_length=1)
    telegram_client_secret: Optional[str] = Field(default=None, min_length=1)
    telegram_enabled: Optional[bool] = None
    google_client_id: Optional[str] = Field(default=None, min_length=1)
    google_client_secret: Optional[str] = Field(default=None, min_length=1)
    yandex_client_id: Optional[str] = Field(default=None, min_length=1)
    yandex_client_secret: Optional[str] = Field(default=None, min_length=1)
    oidc_issuer_url: Optional[str] = Field(default=None, pattern=r"^https://.+", max_length=512)
    oidc_client_id: Optional[str] = Field(default=None, min_length=1)
    oidc_client_secret: Optional[str] = Field(default=None, min_length=1)
    oidc_display_name: Optional[str] = Field(default=None, min_length=1, max_length=100)
    oidc_enabled: Optional[bool] = None
    password_login_enabled: Optional[bool] = None
    passkey_enabled: Optional[bool] = None
    passkey_rp_id: Optional[str] = Field(default=None, min_length=1, max_length=255)
    passkey_origin: Optional[str] = Field(default=None, pattern=r"^https?://.+", max_length=512)


class AppearanceResponse(ResponseModel):
    brand_name: Optional[str] = None
    primary_color: Optional[str] = None
    shader_base: Optional[str] = None
    shader_tones: Optional[list[Optional[str]]] = None
    shader_enabled: bool
    snow_enabled: bool
    snow_drifts_enabled: bool
    has_logo: bool
    has_favicon: bool
    has_app_icon: bool


class UpdateAppearanceRequest(BaseModel):
    brand_name: Optional[str] = Field(default=None, min_length=1, max_length=64)
    primary_color: Optional[str] = Field(default=None, pattern=r"^#[0-9a-fA-F]{6}$")
    # "" goes back to the accent-derived base
    shader_base: Optional[str] = Field(default=None, pattern=r"^(#[0-9a-fA-F]{6})?$")
    shader_tones: Optional[list[Optional[Annotated[str, Field(pattern=r"^#[0-9a-fA-F]{6}$")]]]] = (
        Field(default=None, min_length=3, max_length=3)
    )
    shader_enabled: Optional[bool] = None
    snow_enabled: Optional[bool] = None
    snow_drifts_enabled: Optional[bool] = None


class AccessSettingsResponse(ResponseModel):
    mode: AccessMode
    registration_enabled: bool
    payments_enabled: bool


class UpdateAccessSettingsRequest(BaseModel):
    mode: Optional[AccessMode] = None
    registration_enabled: Optional[bool] = None
    payments_enabled: Optional[bool] = None


class EmailSettingsResponse(ResponseModel):
    host: Optional[str]
    port: int
    security: SmtpSecurity
    username: Optional[str]
    is_password_set: bool
    from_address: Optional[str]
    from_name: Optional[str]
    rate_per_minute: int
    is_configured: bool
    bulk_host: Optional[str]
    bulk_port: int
    bulk_security: SmtpSecurity
    bulk_username: Optional[str]
    is_bulk_password_set: bool
    bulk_from_address: Optional[str]
    bulk_from_name: Optional[str]
    bulk_rate_per_minute: int
    is_bulk_configured: bool


class UpdateEmailSettingsRequest(BaseModel):
    host: Optional[str] = Field(None, min_length=1, max_length=255)
    port: Optional[int] = Field(None, ge=1, le=65535)
    security: Optional[SmtpSecurity] = None
    username: Optional[str] = Field(None, max_length=255)
    password: Optional[str] = Field(None, max_length=1024)
    from_address: Optional[str] = Field(
        None, min_length=1, max_length=255, pattern=r"^[^@\s]+@[^@\s]+$"
    )
    # a line break in a header value makes every send raise
    from_name: Optional[str] = Field(None, max_length=100, pattern=_HEADER_TEXT)
    rate_per_minute: Optional[int] = Field(None, ge=1, le=1000)
    bulk_host: Optional[str] = Field(None, min_length=1, max_length=255)
    bulk_port: Optional[int] = Field(None, ge=1, le=65535)
    bulk_security: Optional[SmtpSecurity] = None
    bulk_username: Optional[str] = Field(None, max_length=255)
    bulk_password: Optional[str] = Field(None, max_length=1024)
    bulk_from_address: Optional[str] = Field(
        None, min_length=1, max_length=255, pattern=r"^[^@\s]+@[^@\s]+$"
    )
    bulk_from_name: Optional[str] = Field(None, max_length=100, pattern=_HEADER_TEXT)
    bulk_rate_per_minute: Optional[int] = Field(None, ge=1, le=1000)

    @field_validator(
        "host",
        "username",
        "from_address",
        "from_name",
        "bulk_host",
        "bulk_username",
        "bulk_from_address",
        "bulk_from_name",
        mode="before",
    )
    @classmethod
    def _strip(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value


class ReviewAccessResponse(ResponseModel):
    enabled: bool
    url: Optional[str]
    login: Optional[str]
    password: Optional[str]
    expires_at: Optional[datetime]


class CabinetAuthSettingsResponse(ResponseModel):
    telegram_enabled: bool
    telegram_deeplink_enabled: bool
    telegram_oauth_enabled: bool
    google_enabled: bool
    yandex_enabled: bool
    email_enabled: bool
    restrict_email_domains: bool
    allowed_email_domains: list[str]
    email_required: bool
    captcha_enabled: bool
    captcha_provider: CaptchaProvider
    captcha_mode: CaptchaMode
    captcha_site_key: Optional[str]
    is_captcha_configured: bool


class UpdateCabinetAuthSettingsRequest(BaseModel):
    telegram_enabled: Optional[bool] = None
    telegram_deeplink_enabled: Optional[bool] = None
    telegram_oauth_enabled: Optional[bool] = None
    google_enabled: Optional[bool] = None
    yandex_enabled: Optional[bool] = None
    email_enabled: Optional[bool] = None
    restrict_email_domains: Optional[bool] = None
    allowed_email_domains: Optional[list[str]] = None
    email_required: Optional[bool] = None
    captcha_enabled: Optional[bool] = None
    captcha_provider: Optional[CaptchaProvider] = None
    captcha_mode: Optional[CaptchaMode] = None
    captcha_site_key: Optional[str] = Field(default=None, min_length=1, max_length=255)
    captcha_secret_key: Optional[str] = Field(default=None, min_length=1, max_length=255)

    @field_validator("allowed_email_domains")
    @classmethod
    def _normalize_domains(cls, value: Optional[list[str]]) -> Optional[list[str]]:
        if value is None:
            return None
        return list(
            dict.fromkeys(d for d in (item.strip().lstrip("@").lower() for item in value) if d)
        )


class BotRequirementsResponse(ResponseModel):
    channel_required: bool
    channel_id: Optional[int]
    channel_url: Optional[str]
    trial_channel_guard: bool
    trial_captcha_enabled: bool
    trial_captcha_mode: CaptchaMode
    revoke_trial_on_channel_leave: bool
    revoke_trial_on_bot_block: bool


class UpdateBotRequirementsRequest(BaseModel):
    channel_required: bool = False
    channel_id: Optional[int] = Field(default=None, ge=-INT64_MAX - 1, le=INT64_MAX)
    channel_url: Optional[HttpUrl] = None
    trial_channel_guard: bool = False
    trial_captcha_enabled: Optional[bool] = None
    trial_captcha_mode: Optional[CaptchaMode] = None
    revoke_trial_on_channel_leave: bool = False
    revoke_trial_on_bot_block: bool = False

    @field_validator("channel_id", mode="before")
    @classmethod
    def _channel_id_with_prefix(cls, value: object) -> object:
        # Bot API addresses a channel as -100<id>; many tools show the bare id, never a positive
        # channel id, so a positive one gets the prefix
        if isinstance(value, str) and value.strip().isdigit():
            value = int(value)
        if isinstance(value, int) and not isinstance(value, bool) and value > 0:
            return int(f"{_CHANNEL_ID_PREFIX}{value}")
        return value

    @field_validator("channel_url", mode="before")
    @classmethod
    def _channel_url_with_scheme(cls, value: object) -> object:
        # "t.me/name" as copied from Telegram: the scheme is implied
        if isinstance(value, str) and value.strip() and "://" not in value:
            return f"https://{value.strip()}"
        return value

    @field_validator("channel_url")
    @classmethod
    def _channel_url_on_telegram(cls, value: Optional[HttpUrl]) -> Optional[HttpUrl]:
        if value is not None and (value.host or "").lower() not in _TELEGRAM_LINK_HOSTS:
            raise ValueError("channel_url must be a t.me, telegram.me or telegram.dog link")
        return value


class ShopContactsResponse(ResponseModel):
    bot_username: Optional[str]
    support_url: Optional[str]
    service_open: bool
    purchases_open: bool


class CabinetSettingsResponse(ResponseModel):
    max_active_subscriptions: Optional[int]
    device_single_reset_enabled: bool
    device_all_reset_enabled: bool
    device_all_reset_cooldown_hours: int
    link_reset_enabled: bool
    referral_reset_enabled: bool
    bot_username: Optional[str]
    channel_url: Optional[str]
    support_telegram: Optional[str]
    support_url: Optional[str]
    payments_enabled: bool
    plan_change_credit_enabled: bool
