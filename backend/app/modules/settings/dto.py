from dataclasses import dataclass
from datetime import datetime, tzinfo
from enum import StrEnum, auto
from typing import Optional
from uuid import UUID

from pydantic import Field, SecretStr
from remnapy.enums import TrafficLimitStrategy

from app.core.constants import (
    DEFAULT_ALLOWED_EMAIL_DOMAINS,
    EXPIRY_DISABLE_DEFAULT_AFTER_DAYS,
    EXPIRY_DISABLE_DEFAULT_WARN_DAYS,
    GRACE_DEFAULT_DURATION_DAYS,
)
from app.core.dto import BaseDto, TimestampMixin
from app.core.enums import (
    AccessMode,
    CaptchaMode,
    CaptchaProvider,
    OAuthProvider,
    SmtpSecurity,
    UpperStrEnum,
)
from app.core.utils.time import time_zone


class AppearanceTarget(StrEnum):
    DASHBOARD = auto()
    CABINET = auto()


class AppearanceImageFormat(StrEnum):
    JPG = auto()
    PNG = auto()
    WEBP = auto()
    SVG = auto()


class AppearanceImageKind(StrEnum):
    LOGO = auto()
    FAVICON = auto()
    APP_ICON = auto()


class BotSettingsDto(BaseDto, TimestampMixin):
    token: Optional[SecretStr] = None
    secret_token: Optional[SecretStr] = None
    proxy_url: Optional[SecretStr] = None
    username: Optional[str] = None
    commands_hash: Optional[str] = None
    drop_pending_updates: bool = False
    remove_reply_keyboard: bool = False

    @property
    def is_configured(self) -> bool:
        return self.token is not None and self.secret_token is not None

    @property
    def is_proxy_configured(self) -> bool:
        return self.proxy_url is not None

    @property
    def proxy(self) -> Optional[str]:
        return self.proxy_url.get_secret_value() if self.proxy_url is not None else None


@dataclass(frozen=True, kw_only=True)
class BotStatusDto:
    is_configured: bool
    webhook_url: Optional[str] = None
    pending_update_count: int = 0
    error: Optional[str] = None

    @property
    def is_running(self) -> bool:
        return self.webhook_url is not None and self.error is None


@dataclass(frozen=True, kw_only=True)
class UpdateBotSettingsDto:
    token: Optional[str] = None
    secret_token: Optional[str] = None
    drop_pending_updates: Optional[bool] = None
    remove_reply_keyboard: Optional[bool] = None


class ShopSettingsDto(BaseDto, TimestampMixin):
    # None = unlimited. The column has no default (see
    # core/db/models/shop_settings.py), so this covers a row that doesn't exist yet.
    max_active_subscriptions: Optional[int] = 3
    device_single_reset_enabled: bool = True
    device_single_reset_cooldown_hours: int = 0
    device_all_reset_enabled: bool = True
    device_all_reset_cooldown_hours: int = 0
    link_reset_enabled: bool = True
    link_reset_cooldown_hours: int = 0
    referral_reset_enabled: bool = True
    referral_reset_cooldown_hours: int = 0
    support_telegram: Optional[str] = None
    support_url: Optional[str] = None
    payment_email: Optional[str] = None
    plan_change_credit_enabled: bool = True
    plan_change_traffic_cap_enabled: bool = True
    timezone: str = "UTC"

    @property
    def zone(self) -> tzinfo:
        return time_zone(self.timezone)

    @property
    def support_link(self) -> Optional[str]:
        if self.support_telegram:
            return f"https://t.me/{self.support_telegram}"
        return self.support_url


@dataclass(frozen=True, kw_only=True)
class ShopTimezoneDto:
    timezone: str


class GraceSettingsDto(BaseDto, TimestampMixin):
    enabled: bool = False
    traffic_grace_enabled: bool = False
    internal_squads: list[UUID] = Field(default_factory=list)
    external_squad: Optional[UUID] = None
    traffic_limit_mb: int = 0
    traffic_limit_strategy: TrafficLimitStrategy = TrafficLimitStrategy.NO_RESET
    tag: Optional[str] = None
    duration_days: int = GRACE_DEFAULT_DURATION_DAYS
    expiry_disable_enabled: bool = False
    expiry_disable_after_days: int = EXPIRY_DISABLE_DEFAULT_AFTER_DAYS
    expiry_disable_warn_days: int = EXPIRY_DISABLE_DEFAULT_WARN_DAYS


@dataclass(frozen=True, kw_only=True)
class CabinetSettingsDto:
    # the part of the shop settings a customer needs; the all-devices cooldown lets the cabinet
    # hold its button until the next reset is allowed
    max_active_subscriptions: Optional[int]
    device_single_reset_enabled: bool
    device_all_reset_enabled: bool
    device_all_reset_cooldown_hours: int
    link_reset_enabled: bool
    referral_reset_enabled: bool
    bot_username: Optional[str]
    # the required channel, for the paused-trial hint; None without a bot
    channel_url: Optional[str]
    support_telegram: Optional[str]
    support_url: Optional[str]
    payments_enabled: bool
    plan_change_credit_enabled: bool


@dataclass(frozen=True, kw_only=True)
class UpdateShopSettingsDto:
    # None in max_active_subscriptions means unlimited; fields_set says which
    # fields the caller sent.
    max_active_subscriptions: Optional[int] = None
    device_single_reset_enabled: Optional[bool] = None
    device_single_reset_cooldown_hours: Optional[int] = None
    device_all_reset_enabled: Optional[bool] = None
    device_all_reset_cooldown_hours: Optional[int] = None
    link_reset_enabled: Optional[bool] = None
    link_reset_cooldown_hours: Optional[int] = None
    referral_reset_enabled: Optional[bool] = None
    referral_reset_cooldown_hours: Optional[int] = None
    support_telegram: Optional[str] = None
    support_url: Optional[str] = None
    payment_email: Optional[str] = None
    plan_change_credit_enabled: Optional[bool] = None
    plan_change_traffic_cap_enabled: Optional[bool] = None
    timezone: Optional[str] = None
    fields_set: frozenset[str] = frozenset()


@dataclass(frozen=True, kw_only=True)
class UpdateGraceSettingsDto:
    # None in external_squad and tag clears them; fields_set says which fields the caller sent.
    enabled: Optional[bool] = None
    traffic_grace_enabled: Optional[bool] = None
    internal_squads: Optional[list[UUID]] = None
    external_squad: Optional[UUID] = None
    traffic_limit_mb: Optional[int] = None
    traffic_limit_strategy: Optional[TrafficLimitStrategy] = None
    tag: Optional[str] = None
    duration_days: Optional[int] = None
    expiry_disable_enabled: Optional[bool] = None
    expiry_disable_after_days: Optional[int] = None
    expiry_disable_warn_days: Optional[int] = None
    fields_set: frozenset[str] = frozenset()


class BotCommandDto(BaseDto, TimestampMixin):
    command: str
    sort_order: int = 0
    enabled: bool = True


@dataclass(frozen=True, kw_only=True)
class GetBotCommandsDto:
    # BOT_COMMANDS' order instead of the stored one, for the "reset order" button
    default_order: bool = False


@dataclass(frozen=True, kw_only=True)
class UpdateBotCommandsDto:
    # (command, enabled) in display order
    commands: list[tuple[str, bool]]


@dataclass(frozen=True, kw_only=True)
class SetBotProxyDto:
    proxy_url: str


@dataclass(frozen=True, kw_only=True)
class UpdateBotCommandsResultDto:
    commands: list[BotCommandDto]
    telegram_sync_failed: bool = False


class OAuthSettingsDto(BaseDto, TimestampMixin):
    github_client_id: Optional[str] = None
    github_client_secret: Optional[SecretStr] = None
    github_enabled: bool = False
    telegram_client_id: Optional[str] = None
    telegram_client_secret: Optional[SecretStr] = None
    telegram_enabled: bool = False
    google_client_id: Optional[str] = None
    google_client_secret: Optional[SecretStr] = None
    yandex_client_id: Optional[str] = None
    yandex_client_secret: Optional[SecretStr] = None
    oidc_issuer_url: Optional[str] = None
    oidc_client_id: Optional[str] = None
    oidc_client_secret: Optional[SecretStr] = None
    oidc_display_name: Optional[str] = None
    oidc_enabled: bool = False
    password_login_enabled: bool = True
    passkey_enabled: bool = False
    passkey_rp_id: Optional[str] = None
    passkey_origin: Optional[str] = None
    owner_claim_pending: bool = False

    @property
    def is_github_configured(self) -> bool:
        return self.github_client_id is not None and self.github_client_secret is not None

    @property
    def is_telegram_configured(self) -> bool:
        return self.telegram_client_id is not None and self.telegram_client_secret is not None

    @property
    def is_google_configured(self) -> bool:
        return self.google_client_id is not None and self.google_client_secret is not None

    @property
    def is_yandex_configured(self) -> bool:
        return self.yandex_client_id is not None and self.yandex_client_secret is not None

    @property
    def is_github_usable(self) -> bool:
        return self.is_github_configured and self.github_enabled

    @property
    def is_telegram_usable(self) -> bool:
        return self.is_telegram_configured and self.telegram_enabled

    @property
    def is_oidc_configured(self) -> bool:
        # display_name is the login button's label, so it's required too
        return (
            self.oidc_issuer_url is not None
            and self.oidc_client_id is not None
            and self.oidc_client_secret is not None
            and self.oidc_display_name is not None
        )

    @property
    def is_oidc_usable(self) -> bool:
        return self.is_oidc_configured and self.oidc_enabled

    @property
    def is_passkey_configured(self) -> bool:
        return self.passkey_rp_id is not None and self.passkey_origin is not None

    @property
    def is_passkey_usable(self) -> bool:
        return self.is_passkey_configured and self.passkey_enabled


@dataclass(frozen=True, kw_only=True)
class UpdateOAuthSettingsDto:
    github_client_id: Optional[str] = None
    github_client_secret: Optional[str] = None
    github_enabled: Optional[bool] = None
    telegram_client_id: Optional[str] = None
    telegram_client_secret: Optional[str] = None
    telegram_enabled: Optional[bool] = None
    google_client_id: Optional[str] = None
    google_client_secret: Optional[str] = None
    yandex_client_id: Optional[str] = None
    yandex_client_secret: Optional[str] = None
    oidc_issuer_url: Optional[str] = None
    oidc_client_id: Optional[str] = None
    oidc_client_secret: Optional[str] = None
    oidc_display_name: Optional[str] = None
    oidc_enabled: Optional[bool] = None
    password_login_enabled: Optional[bool] = None
    passkey_enabled: Optional[bool] = None
    passkey_rp_id: Optional[str] = None
    passkey_origin: Optional[str] = None


class AppearanceSettingsDto(BaseDto, TimestampMixin):
    brand_name: Optional[str] = None
    primary_color: Optional[str] = None
    shader_base: Optional[str] = None
    shader_tones: Optional[list[Optional[str]]] = None
    shader_enabled: bool = True
    snow_enabled: bool = False
    snow_drifts_enabled: bool = False
    has_logo: bool = False
    has_favicon: bool = False
    has_app_icon: bool = False
    logo_content_type: Optional[str] = None
    favicon_content_type: Optional[str] = None
    app_icon_content_type: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class UpdateAppearanceSettingsDto:
    target: AppearanceTarget
    brand_name: Optional[str] = None
    primary_color: Optional[str] = None
    # "" clears it back to the accent-derived base
    shader_base: Optional[str] = None
    shader_tones: Optional[list[Optional[str]]] = None
    shader_enabled: Optional[bool] = None
    snow_enabled: Optional[bool] = None
    snow_drifts_enabled: Optional[bool] = None


@dataclass(frozen=True, kw_only=True)
class UploadAppearanceImageDto:
    target: AppearanceTarget
    kind: AppearanceImageKind
    content_type: str
    data: bytes


@dataclass(frozen=True, kw_only=True)
class DeleteAppearanceImageDto:
    target: AppearanceTarget
    kind: AppearanceImageKind


class AccessSettingsDto(BaseDto, TimestampMixin):
    mode: AccessMode = AccessMode.PUBLIC
    registration_enabled: bool = True
    payments_enabled: bool = True


@dataclass(frozen=True, kw_only=True)
class UpdateAccessSettingsDto:
    mode: Optional[AccessMode] = None
    registration_enabled: Optional[bool] = None
    payments_enabled: Optional[bool] = None


class EmailSettingsDto(BaseDto, TimestampMixin):
    host: Optional[str] = None
    port: int = 587
    security: SmtpSecurity = SmtpSecurity.STARTTLS
    username: Optional[str] = None
    password: Optional[SecretStr] = None
    from_address: Optional[str] = None
    from_name: Optional[str] = None
    rate_per_minute: int = 60
    bulk_host: Optional[str] = None
    bulk_port: int = 587
    bulk_security: SmtpSecurity = SmtpSecurity.STARTTLS
    bulk_username: Optional[str] = None
    bulk_password: Optional[SecretStr] = None
    bulk_from_address: Optional[str] = None
    bulk_from_name: Optional[str] = None
    bulk_rate_per_minute: int = 60

    @property
    def is_configured(self) -> bool:
        return self.host is not None and self.from_address is not None

    @property
    def is_password_set(self) -> bool:
        return self.password is not None

    @property
    def is_bulk_configured(self) -> bool:
        return self.bulk_host is not None and self.bulk_from_address is not None

    @property
    def is_bulk_password_set(self) -> bool:
        return self.bulk_password is not None

    def profile(self, *, bulk: bool) -> "SmtpProfileDto":
        if bulk and self.is_bulk_configured:
            return SmtpProfileDto(
                host=self.bulk_host,
                port=self.bulk_port,
                security=self.bulk_security,
                username=self.bulk_username,
                password=self.bulk_password,
                from_address=self.bulk_from_address,
                from_name=self.bulk_from_name,
                rate_per_minute=self.bulk_rate_per_minute,
                is_bulk=True,
            )
        return SmtpProfileDto(
            host=self.host,
            port=self.port,
            security=self.security,
            username=self.username,
            password=self.password,
            from_address=self.from_address,
            from_name=self.from_name,
            rate_per_minute=self.rate_per_minute,
            is_bulk=False,
        )


@dataclass(frozen=True, kw_only=True)
class SmtpProfileDto:
    host: Optional[str]
    port: int
    security: SmtpSecurity
    username: Optional[str]
    password: Optional[SecretStr]
    from_address: Optional[str]
    from_name: Optional[str]
    # broadcast letters per minute through this server
    rate_per_minute: int
    is_bulk: bool

    @property
    def is_configured(self) -> bool:
        return self.host is not None and self.from_address is not None


@dataclass(frozen=True, kw_only=True)
class UpdateEmailSettingsDto:
    host: Optional[str] = None
    port: Optional[int] = None
    security: Optional[SmtpSecurity] = None
    username: Optional[str] = None
    password: Optional[str] = None
    from_address: Optional[str] = None
    from_name: Optional[str] = None
    rate_per_minute: Optional[int] = None
    bulk_host: Optional[str] = None
    bulk_port: Optional[int] = None
    bulk_security: Optional[SmtpSecurity] = None
    bulk_username: Optional[str] = None
    bulk_password: Optional[str] = None
    bulk_from_address: Optional[str] = None
    bulk_from_name: Optional[str] = None
    bulk_rate_per_minute: Optional[int] = None


class CabinetAuthSettingsDto(BaseDto, TimestampMixin):
    telegram_enabled: bool = False
    telegram_deeplink_enabled: bool = False
    telegram_oauth_enabled: bool = False
    google_enabled: bool = False
    yandex_enabled: bool = False
    email_enabled: bool = False
    restrict_email_domains: bool = True
    allowed_email_domains: list[str] = Field(
        default_factory=lambda: list(DEFAULT_ALLOWED_EMAIL_DOMAINS)
    )
    email_required: bool = False
    captcha_enabled: bool = False
    captcha_provider: CaptchaProvider = CaptchaProvider.TURNSTILE
    captcha_mode: CaptchaMode = CaptchaMode.ALWAYS
    captcha_site_key: Optional[str] = None
    captcha_secret_key: Optional[SecretStr] = None
    review_login: Optional[str] = None
    review_password: Optional[SecretStr] = None
    review_expires_at: Optional[datetime] = None

    def is_review_access_active(self, now: datetime) -> bool:
        return (
            self.review_login is not None
            and self.review_password is not None
            and self.review_expires_at is not None
            and self.review_expires_at > now
        )

    @property
    def is_captcha_configured(self) -> bool:
        return self.captcha_site_key is not None and self.captcha_secret_key is not None

    @property
    def has_browser_sign_in(self) -> bool:
        return (
            self.telegram_deeplink_enabled
            or self.email_enabled
            or self.telegram_oauth_enabled
            or self.google_enabled
            or self.yandex_enabled
        )

    def is_oauth_enabled(self, provider: OAuthProvider) -> bool:
        if provider is OAuthProvider.TELEGRAM:
            return self.telegram_oauth_enabled
        if provider is OAuthProvider.GOOGLE:
            return self.google_enabled
        if provider is OAuthProvider.YANDEX:
            return self.yandex_enabled
        return False


@dataclass(frozen=True, kw_only=True)
class ReviewAccessDto:
    enabled: bool
    # None while CABINET_DOMAIN is unset
    url: Optional[str]
    login: Optional[str]
    password: Optional[str]
    expires_at: Optional[datetime]


@dataclass(frozen=True, kw_only=True)
class UpdateCabinetAuthSettingsDto:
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
    captcha_site_key: Optional[str] = None
    captcha_secret_key: Optional[str] = None


class BotRequirementsDto(BaseDto, TimestampMixin):
    channel_required: bool = False
    channel_id: Optional[int] = None
    channel_url: Optional[str] = None
    trial_channel_guard: bool = False
    trial_captcha_enabled: bool = False
    trial_captcha_mode: CaptchaMode = CaptchaMode.SURGE
    revoke_trial_on_channel_leave: bool = False
    revoke_trial_on_bot_block: bool = False


@dataclass(frozen=True, kw_only=True)
class UpdateBotRequirementsDto:
    # full replace: None clears a field
    channel_required: bool
    channel_id: Optional[int]
    channel_url: Optional[str]
    trial_channel_guard: bool
    # None keeps the stored value: older dashboards don't send these
    trial_captcha_enabled: Optional[bool] = None
    trial_captcha_mode: Optional[CaptchaMode] = None
    revoke_trial_on_channel_leave: bool = False
    revoke_trial_on_bot_block: bool = False


@dataclass(frozen=True, kw_only=True)
class AppearanceImageDto:
    data: bytes
    content_type: str


class BotStatusKind(UpperStrEnum):
    STARTED = auto()
    STOPPED = auto()
    WEBHOOK_FAILED = auto()
    CHANNEL_CHECK_FAILED = auto()


@dataclass(frozen=True, kw_only=True)
class ReportBotStatusDto:
    kind: BotStatusKind
    detail: Optional[str] = None
    channel_id: Optional[int] = None
    uptime_seconds: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class ShopContactsDto:
    """What a page outside the cabinet links to. A restricted shop names only its support."""

    bot_username: Optional[str]
    support_url: Optional[str]
    service_open: bool
    purchases_open: bool
