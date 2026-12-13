from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from enum import StrEnum, auto
from typing import Any, Final, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field
from remnapy.enums import TrafficLimitStrategy
from remnapy.models.webhook import WebhookPayloadDto

from app.core.constants import DEFAULT_PAGE_SIZE, ZERO_AMOUNT
from app.core.dto import BaseDto, TimestampMixin
from app.core.enums import (
    AddOnType,
    CreditSegmentKind,
    Currency,
    Locale,
    PlanBadge,
    PlanType,
    PurchaseChannel,
    PurchaseType,
    SubscriptionStatus,
    UpperStrEnum,
)
from app.core.utils.time import datetime_now
from app.modules.plans import PlanDto
from app.modules.subscriptions.events import PanelSyncDirection, StatusSyncSource
from app.modules.subscriptions.unlimited import is_unlimited_expiry
from app.modules.users import UserDto

# what a row the panel expired may still say when the expiry webhook was lost
LIVE_STATUSES: Final[frozenset[SubscriptionStatus]] = frozenset(
    {SubscriptionStatus.ACTIVE, SubscriptionStatus.LIMITED}
)


class SubscriptionSort(StrEnum):
    CREATED_AT = "created_at"
    EXPIRE_AT = "expire_at"


@dataclass(frozen=True, kw_only=True)
class PlanSnapshot:
    plan_id: int
    public_code: str
    name: str
    price_paid: Decimal
    currency: Currency
    duration_days: int
    # captured at checkout or redemption, so provisioning (NEW/CHANGE) never
    # looks the plan up again
    traffic_limit: int
    device_limit: int
    traffic_limit_strategy: TrafficLimitStrategy
    is_trial: bool
    traffic_reset_by_core: bool = False
    internal_squads: list[UUID] = field(default_factory=list)
    external_squad: Optional[UUID] = None
    tag: Optional[str] = None
    # the plan's translated names at checkout; `name` for a locale it has none for
    names: dict[Locale, str] = field(default_factory=dict)
    # a custom emoji, and the plain glyph shown where it can't render
    icon_emoji_id: Optional[str] = None
    icon_emoji_fallback: Optional[str] = None

    def display_name(self, locale: Locale) -> str:
        return self.names.get(locale, self.name)

    def terms_differ(self, other: "PlanSnapshot") -> bool:
        """Whether the two sell different service: limits, traffic strategy or squads."""
        return (
            self.traffic_limit,
            self.device_limit,
            self.traffic_limit_strategy,
            self.traffic_reset_by_core,
            sorted(self.internal_squads),
            self.external_squad,
        ) != (
            other.traffic_limit,
            other.device_limit,
            other.traffic_limit_strategy,
            other.traffic_reset_by_core,
            sorted(other.internal_squads),
            other.external_squad,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "plan_id": self.plan_id,
            "public_code": self.public_code,
            "name": self.name,
            "price_paid": str(self.price_paid),
            "currency": self.currency.value,
            "duration_days": self.duration_days,
            "traffic_limit": self.traffic_limit,
            "device_limit": self.device_limit,
            "traffic_limit_strategy": self.traffic_limit_strategy.value,
            **({"traffic_reset_by_core": True} if self.traffic_reset_by_core else {}),
            "is_trial": self.is_trial,
            "internal_squads": [str(squad) for squad in self.internal_squads],
            "external_squad": str(self.external_squad) if self.external_squad else None,
            "tag": self.tag,
            "names": {locale.value: name for locale, name in self.names.items()},
            "icon_emoji_id": self.icon_emoji_id,
            "icon_emoji_fallback": self.icon_emoji_fallback,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> "PlanSnapshot":
        return cls(
            plan_id=data["plan_id"],
            public_code=data["public_code"],
            name=data["name"],
            price_paid=Decimal(data["price_paid"]),
            currency=Currency(data["currency"]),
            duration_days=data["duration_days"],
            traffic_limit=data["traffic_limit"],
            device_limit=data["device_limit"],
            traffic_limit_strategy=TrafficLimitStrategy(data["traffic_limit_strategy"]),
            traffic_reset_by_core=data.get("traffic_reset_by_core", False) is True,
            is_trial=data["is_trial"],
            internal_squads=[UUID(squad) for squad in data["internal_squads"]],
            external_squad=UUID(data["external_squad"]) if data["external_squad"] else None,
            tag=data.get("tag"),
            names={Locale(locale): name for locale, name in (data.get("names") or {}).items()},
            icon_emoji_id=data.get("icon_emoji_id"),
            icon_emoji_fallback=data.get("icon_emoji_fallback"),
        )

    @classmethod
    def from_plan(
        cls,
        plan: PlanDto,
        *,
        price_paid: Decimal,
        currency: Currency,
        duration_days: int,
        is_trial: bool = False,
    ) -> "PlanSnapshot":
        return cls(
            plan_id=plan.id,
            public_code=plan.public_code,
            name=plan.name,
            price_paid=price_paid,
            currency=currency,
            duration_days=duration_days,
            traffic_limit=plan.traffic_limit,
            device_limit=plan.device_limit,
            traffic_limit_strategy=plan.traffic_limit_strategy,
            traffic_reset_by_core=plan.traffic_reset_by_core and not (plan.is_trial or is_trial),
            is_trial=plan.is_trial or is_trial,
            internal_squads=plan.internal_squads,
            external_squad=plan.external_squad,
            tag=plan.tag,
            names=plan.localized_names(),
            icon_emoji_id=plan.icon_emoji_id,
            icon_emoji_fallback=plan.icon_emoji_fallback,
        )


class CreditSegmentDto(BaseDto, TimestampMixin):
    """A stretch of a subscription's term and what was paid for it."""

    id: int
    subscription_id: int
    kind: CreditSegmentKind
    payment_key: Optional[str] = None
    traffic_reset_at: Optional[datetime] = None
    traffic_pace: Decimal = Decimal(1)
    paid: Decimal
    currency: Currency
    seconds: int
    # None: an unlimited term
    ends_at: Optional[datetime] = None
    replaced_expire_at: Optional[datetime] = None
    superseded_by_id: Optional[int] = None

    @property
    def is_live(self) -> bool:
        return self.superseded_by_id is None


@dataclass(frozen=True, kw_only=True)
class CreateCreditSegmentDto:
    subscription_id: int
    kind: CreditSegmentKind
    paid: Decimal
    currency: Currency
    seconds: int
    ends_at: Optional[datetime]
    payment_key: Optional[str] = None
    traffic_reset_at: Optional[datetime] = None
    traffic_pace: Decimal = Decimal(1)
    replaced_expire_at: Optional[datetime] = None


class AddOnEntitlementDto(BaseDto, TimestampMixin):
    subscription_id: int
    addon_id: Optional[int] = None
    type: AddOnType
    amount: int
    granted_at: datetime


class SubscriptionDto(BaseDto, TimestampMixin):
    user_id: int
    remnawave_user_id: int
    status: SubscriptionStatus
    is_trial: bool = False
    traffic_limit: int
    device_limit: int
    # traffic_limit/device_limit plus addon_entitlements, computed at read time
    effective_traffic_limit: int
    effective_device_limit: int
    traffic_limit_strategy: TrafficLimitStrategy = TrafficLimitStrategy.NO_RESET
    tag: Optional[str] = None
    internal_squads: list[UUID] = Field(default_factory=list)
    external_squad: Optional[UUID] = None
    expire_at: datetime
    url: str
    plan_snapshot: PlanSnapshot
    traffic_cycle_anchor_at: Optional[datetime] = None
    traffic_cycle_period_days: Optional[int] = None
    traffic_cycle_next_at: Optional[datetime] = None
    traffic_cycle_last_reset_at: Optional[datetime] = None
    device_single_reset_at: Optional[datetime] = None
    device_all_reset_at: Optional[datetime] = None
    link_reset_at: Optional[datetime] = None
    first_connected_at: Optional[datetime] = None
    panel_created_at: Optional[datetime] = None
    term_anchor_day: Optional[int] = None
    replaced_paid: bool = False
    paused_by_channel_leave: bool = False
    grace_until: Optional[datetime] = None
    grace_started_at: Optional[datetime] = None
    grace_ended_at: Optional[datetime] = None
    panel_restore_due_at: Optional[datetime] = None
    expiry_disabled_at: Optional[datetime] = None
    expiry_disable_handled_at: Optional[datetime] = None
    expiry_disable_warned_at: Optional[datetime] = None
    addon_entitlements: list[AddOnEntitlementDto] = Field(default_factory=list)

    @property
    def managed_traffic_cycle(self) -> bool:
        return self.traffic_cycle_anchor_at is not None

    @property
    def traffic_reset_at(self) -> Optional[datetime]:
        if self.traffic_cycle_next_at is None or self.traffic_cycle_next_at >= self.expire_at:
            return None
        if self.status not in LIVE_STATUSES:
            return None
        return self.traffic_cycle_next_at

    @property
    def is_unlimited(self) -> bool:
        return is_unlimited_expiry(self.expire_at)

    @property
    def disabled_by_expiry(self) -> bool:
        """Switched off by the expiry rule: a renewal or plan change turns it back on."""
        return self.status is SubscriptionStatus.DISABLED and self.expiry_disabled_at is not None

    @property
    def customer_status(self) -> SubscriptionStatus:
        """The status as the customer sees it: what the bot and the cabinet show, and checks
        made on their behalf (connect button, rewards, promocodes, notifications). `status` is
        the row as last synced from the panel, for panel sync, lifecycle transitions, locks and
        admin views. A date computed from the term uses `expire_at` (`max(expire_at, now)`),
        whatever the status."""
        # to the customer it is an expired subscription to renew, not an admin's switch-off
        if self.disabled_by_expiry:
            return SubscriptionStatus.EXPIRED
        # a lost expiry webhook leaves the row live past its date
        if self.status in LIVE_STATUSES and self.expire_at <= datetime_now():
            return SubscriptionStatus.EXPIRED
        return self.status


@dataclass(frozen=True, kw_only=True)
class ActivateTrialDto:
    # the cabinet opened inside Telegram; the bot's own gate covers the bot
    mini_app: bool = False
    channel: PurchaseChannel = PurchaseChannel.BOT


@dataclass(frozen=True, kw_only=True)
class OwnSubscriptionUsageDto:
    subscription: SubscriptionDto
    used_traffic: Optional[int]


@dataclass(frozen=True, kw_only=True)
class SubscriptionListItemDto:
    subscription: SubscriptionDto
    # None once the account is deleted
    user_name: Optional[str]


@dataclass(frozen=True, kw_only=True)
class PanelSquadDto:
    uuid: UUID
    name: str
    kind: Literal["internal", "external"]


@dataclass(frozen=True, kw_only=True)
class SubscriptionDetailsDto:
    subscription: SubscriptionDto
    activity: "PanelActivityDto"
    credit_segments: list[CreditSegmentDto]


@dataclass(frozen=True, kw_only=True)
class PanelActivityDto:
    """What only the panel knows about its user; None where it couldn't be read."""

    used_traffic: Optional[int] = None
    online_at: Optional[datetime] = None
    # the newest subscription request
    sub_last_opened_at: Optional[datetime] = None
    sub_last_user_agent: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class SubscriptionOverviewCountsDto:
    active: int
    limited: int
    expired: int
    disabled: int
    expiring: int
    paid_active: int
    active_trials: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionListStatsDto:
    paid_active: int
    active_trials: int
    # paid, expiring within EXPIRING_WITHIN
    expiring: int
    # of them within EXPIRING_URGENT
    expiring_urgent: int
    limited: int
    disabled: int
    paying: int
    paying_never_connected: int


@dataclass(frozen=True, kw_only=True)
class LiveSubscriptionDto:
    user_id: int
    is_trial: bool
    is_paid: bool
    status: SubscriptionStatus
    expire_at: datetime
    plan_name: str
    price_paid: Decimal
    currency: Currency
    duration_days: int


@dataclass(frozen=True, kw_only=True)
class CreateSubscriptionDto:
    user_id: int
    remnawave_user_id: int
    status: SubscriptionStatus
    traffic_limit: int
    device_limit: int
    expire_at: datetime
    url: str
    plan_snapshot: PlanSnapshot
    traffic_limit_strategy: TrafficLimitStrategy = TrafficLimitStrategy.NO_RESET
    is_trial: bool = False
    tag: Optional[str] = None
    internal_squads: list[UUID] = field(default_factory=list)
    external_squad: Optional[UUID] = None
    panel_created_at: Optional[datetime] = None
    term_anchor_day: Optional[int] = None
    replaced_paid: bool = False
    traffic_cycle_anchor_at: Optional[datetime] = None
    traffic_cycle_period_days: Optional[int] = None
    traffic_cycle_next_at: Optional[datetime] = None
    traffic_cycle_last_reset_at: Optional[datetime] = None


@dataclass(frozen=True, kw_only=True)
class SubscriptionSquadsDto:
    internal_squads: list[UUID]
    external_squad: Optional[UUID]


@dataclass(frozen=True, kw_only=True)
class UpdateSubscriptionDto:
    subscription_id: int
    tag: Optional[str] = None
    traffic_limit: Optional[int] = None
    device_limit: Optional[int] = None
    traffic_limit_strategy: Optional[TrafficLimitStrategy] = None
    expire_at: Optional[datetime] = None
    # None above means "leave as is"; these were sent as null to empty them
    cleared: frozenset[str] = frozenset()
    # needs SUBSCRIPTIONS_SQUADS_MANAGE on top of SUBSCRIPTIONS_UPDATE
    squads: Optional[SubscriptionSquadsDto] = None


@dataclass(frozen=True, kw_only=True)
class UpdateSubscriptionSquadsDto:
    subscription_id: int
    internal_squads: list[UUID]
    external_squad: Optional[UUID]


@dataclass(frozen=True, kw_only=True)
class PurchaseSubscriptionDto:
    user_id: int
    plan_snapshot: PlanSnapshot
    duration_days: int
    # price_paid is what the user actually paid (post-discount). base_price,
    # when set, is the undiscounted list price and is used as the CHANGE
    # proration denominator; None means "same as price_paid".
    price_paid: Decimal
    base_price: Optional[Decimal] = None
    currency: Currency
    purchase_type: PurchaseType
    target_subscription_id: Optional[int] = None
    idempotency_key: Optional[str] = None
    # set by PurchaseSubscriptionUseCase from its own claim of idempotency_key
    claim_token: Optional[datetime] = None
    # False for a paid checkout order: the cap was enforced at checkout, and
    # refusing after the charge leaves the customer paid with nothing. A free
    # order keeps it.
    enforce_subscription_cap: bool = True
    # False for a paid order too: a disabled target was refused at checkout,
    # and one disabled after the charge is still owed its renewal
    refuse_disabled_target: bool = True
    # False for an admin grant/plan change: the caller publishes its own
    # actor-and-target event instead of a purchase by the admin
    publish_event: bool = True
    # CHANGE only: keep the target's expire_at instead of now + days + credit
    keep_expire_at: bool = False
    # referral bonus days: plain days, not a plan term read as calendar months
    exact_days: bool = False
    # zero the panel's traffic counter; set for a customer's paid order (a
    # CHANGE's credit already deducts the spent traffic), never for an admin grant
    reset_traffic: bool = False
    # RENEW only: give the subscription the snapshot's tag and, when the plan was
    # edited since the target was sold, its limits, strategy and squads; set for a
    # checkout order, whose snapshot is the plan as sold now, not the target's own
    apply_current_plan: bool = False
    # an admin issues a renewal whose subscription moved to another plan: its days
    # go on, the plan stays; otherwise such a renewal is refused and held
    renew_other_plan: bool = False
    # CHANGE to unlimited: the old unlimited payment checkout took off the price;
    # None for an order queued before it was stored, which credits it afresh
    change_credit: Optional[Decimal] = None


@dataclass(frozen=True, kw_only=True)
class PurchaseRollbackDto:
    purchase_type: PurchaseType
    target_subscription_id: Optional[int]
    fulfilled_subscription_id: Optional[int]
    duration_days: int
    price_paid: Decimal
    currency: Currency
    has_later_paid_order: bool
    # the order's purchase key: a renewal that reached the panel but not the
    # database is found by the expiry pinned on it
    idempotency_key: Optional[str] = None
    # what the renewal really added; None on an order from when a term was plain days
    added_days: Optional[int] = None

    @property
    def days_to_take_back(self) -> int:
        return self.added_days if self.added_days is not None else self.duration_days


@dataclass(frozen=True, kw_only=True)
class RollbackPreviewDto:
    available: bool
    blocked_reason: Optional[str]
    old_term_expired: bool


@dataclass(frozen=True, kw_only=True)
class GrantAddOnDto:
    subscription_id: int
    addon_id: int
    idempotency_key: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class GrantSubscriptionDto:
    user_id: int
    plan_id: int
    duration_days: int


@dataclass(frozen=True, kw_only=True)
class ChangeSubscriptionPlanDto:
    subscription_id: int
    plan_id: int
    # None keeps the current expire_at
    duration_days: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class RemnawaveWebhookDto:
    body: bytes
    headers: dict[str, str]


@dataclass(frozen=True, kw_only=True)
class ProcessRemnawaveWebhookDto:
    # the body as the panel signed it, already verified by the api
    body: str


@dataclass(frozen=True, kw_only=True)
class PanelConfigDto:
    """What the panel holds for a user, in the subscription row's terms; the
    limits are the effective ones, add-ons included."""

    url: str
    traffic_limit: int  # GB, 0 = unlimited
    device_limit: int  # 0 = unlimited
    traffic_limit_strategy: TrafficLimitStrategy
    tag: Optional[str]
    internal_squads: list[UUID]
    external_squad: Optional[UUID]


@dataclass(frozen=True, kw_only=True)
class SyncSubscriptionStatusDto:
    remnawave_user_id: int
    status: SubscriptionStatus
    source: StatusSyncSource
    expire_at: Optional[datetime] = None
    first_connected_at: Optional[datetime] = None
    panel_created_at: Optional[datetime] = None
    # None: the source only knows status and dates
    config: Optional[PanelConfigDto] = None


class PanelSyncResultDto(BaseDto):
    direction: PanelSyncDirection
    checked: int
    updated: int
    failed: int
    # panel users gone (from panel only)
    missing: int
    # rows given a new panel user in place of a gone one (to panel only)
    recreated: int = 0
    # rows made for a shop user's panel user without one (from panel only)
    imported: int = 0
    # customers made for the imported rows (from panel only)
    users_created: int = 0
    # shop users' panel users without a row, deleted (to panel only)
    deleted: int = 0
    # panel users left unimported: their shop user is at the subscription cap (from panel only)
    over_limit: int = 0
    finished_at: datetime


@dataclass(frozen=True, kw_only=True)
class SyncFromPanelOptionsDto:
    # import panel users the shop didn't name, matched by Telegram id or email
    adopt_unnamed: bool
    # skip a panel user whose shop user is at max_active_subscriptions
    respect_subscription_limit: bool
    # a customer for a panel user nobody in the shop matches, by its Telegram id
    create_users: bool = False


@dataclass(frozen=True, kw_only=True)
class SyncToPanelOptionsDto:
    recreate_missing: bool
    delete_orphans: bool
    # a squad gone from the panel -> its replacement, None drops it
    squad_replacements: dict[UUID, Optional[UUID]] = field(default_factory=dict)


class PanelSyncStatusDto(BaseDto):
    direction: PanelSyncDirection
    running: bool
    last: Optional[PanelSyncResultDto] = None


class PanelSyncStatusesDto(BaseDto):
    from_panel: PanelSyncStatusDto
    to_panel: PanelSyncStatusDto


class PanelFieldDiffDto(BaseDto):
    field: str
    shop: str
    panel: str


@dataclass(frozen=True, kw_only=True)
class DeletedSubscriptionsDto:
    deleted: int


class MissingSquadDto(BaseDto):
    uuid: UUID
    kind: Literal["internal", "external"]
    # subscriptions holding it, among the ones the check covered
    subscriptions: int = 1


class SubscriptionPanelDiffDto(BaseDto):
    subscription_id: int
    missing_in_panel: bool
    fields: list[PanelFieldDiffDto]
    # the row's squads the panel no longer has: a push fails until they're replaced
    missing_squads: list[MissingSquadDto] = Field(default_factory=list)


class PanelMatch(UpperStrEnum):
    TELEGRAM_ID = auto()
    EMAIL = auto()
    MANUAL = auto()


class PanelCandidateState(UpperStrEnum):
    FREE = auto()
    # may be a purchase whose row hasn't committed yet
    RECENT = auto()
    LINKED_ELSEWHERE = auto()
    LINKED_HERE = auto()


class PanelCandidateDto(BaseDto):
    remnawave_user_id: int
    username: str
    status: SubscriptionStatus
    expire_at: datetime
    traffic_limit: int
    device_limit: int
    tag: Optional[str]
    telegram_id: Optional[int]
    email: Optional[str]
    matched_by: list[PanelMatch]
    state: PanelCandidateState
    linked_user_id: Optional[int] = None
    linked_subscription_id: Optional[int] = None
    # the plan a link would land on
    plan_name: str


class UserPanelSubscriptionDto(BaseDto):
    subscription: SubscriptionDto
    diff: SubscriptionPanelDiffDto


class UserPanelCandidatesDto(BaseDto):
    subscriptions: list[UserPanelSubscriptionDto]
    candidates: list[PanelCandidateDto]


@dataclass(frozen=True, kw_only=True)
class LinkPanelUserDto:
    user_id: int
    remnawave_user_id: int
    respect_subscription_limit: bool


@dataclass(frozen=True, kw_only=True)
class LookupPanelUserDto:
    user_id: int
    query: str


@dataclass(frozen=True, kw_only=True)
class PushSubscriptionToPanelDto:
    subscription_id: int
    # a squad gone from the panel -> its replacement, None drops it
    squad_replacements: dict[UUID, Optional[UUID]] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class SubscriptionConfigUpdateDto:
    subscription_id: int
    url: str
    traffic_limit: int
    device_limit: int
    traffic_limit_strategy: TrafficLimitStrategy
    tag: Optional[str]
    internal_squads: list[UUID]
    external_squad: Optional[UUID]
    # add-on types whose grants the panel's lower limit overrode
    removed_addon_types: frozenset[AddOnType]


@dataclass(frozen=True, kw_only=True)
class PublishPanelEventDto:
    payload: WebhookPayloadDto


@dataclass(frozen=True, kw_only=True)
class CatalogPriceDto:
    currency: Currency
    price: Decimal
    # the price with the plan's running promotion off it, None while there is none
    discounted_price: Optional[Decimal] = None


@dataclass(frozen=True, kw_only=True)
class CatalogDurationDto:
    days: int
    order_index: int
    prices: list[CatalogPriceDto]


@dataclass(frozen=True, kw_only=True)
class CatalogPlanDto:
    id: int
    name: str
    description: Optional[str]
    badge: Optional[PlanBadge]
    type: PlanType
    traffic_limit_strategy: TrafficLimitStrategy
    traffic_limit: int
    device_limit: int
    is_trial: bool
    order_index: int
    durations: list[CatalogDurationDto]
    allow_renewal: bool = True
    # the plan's promotion running now: 0 and None while there is none
    discount_percent: int = 0
    discount_ends_at: Optional[datetime] = None
    # a custom emoji, and the plain glyph shown where it can't render
    icon_emoji_id: Optional[str] = None
    icon_emoji_fallback: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class ListActivePlansDto:
    # a plan's public code: the catalog shrinks to that one plan, LINK plans included
    plan_code: Optional[str] = None
    # the catalog shrinks to that subscription's plan, whatever its availability
    renew_subscription_id: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class PlanCatalogDto:
    plans: list[CatalogPlanDto]
    anchor_currency: Currency


@dataclass(frozen=True, kw_only=True)
class SubscriptionRefDto:
    subscription_id: int


@dataclass(frozen=True, kw_only=True)
class DeleteDeviceDto:
    subscription_id: int
    hwid: str


@dataclass(frozen=True, kw_only=True)
class AdminDeleteDeviceDto:
    subscription_id: int
    hwid: str


@dataclass(frozen=True, kw_only=True)
class ApplyBlacklistSubscriptionActionDto:
    user_ids: list[int]


@dataclass(frozen=True, kw_only=True)
class SetSubscriptionEnabledDto:
    subscription_id: int
    enabled: bool


@dataclass(frozen=True, kw_only=True)
class GetAvailableTrialDto:
    plan: Optional[PlanDto]
    is_trial_available: bool
    duration_days: Optional[int] = None
    # the trial's one duration, priced in the anchor currency; 0 for a free trial
    price: Decimal = ZERO_AMOUNT
    currency: Optional[Currency] = None
    # the same duration in every currency, as the catalog prices it: a paid trial
    # is checked out in whichever currency the chosen gateway takes
    prices: tuple[CatalogPriceDto, ...] = ()

    @property
    def is_free(self) -> bool:
        return self.price == 0


class DeviceDto(BaseModel):
    hwid: str
    # the customer's own, kept by the shop: the panel has none
    name: Optional[str]
    platform: Optional[str]
    os_version: Optional[str]
    device_model: Optional[str]
    # the client app and its version, read off the user agent
    app: Optional[str]
    user_agent: Optional[str]
    created_at: datetime
    # the device's last subscription request, as the panel records it
    last_fetched_at: datetime


@dataclass(frozen=True, kw_only=True)
class RenameDeviceDto:
    subscription_id: int
    hwid: str
    # empty or None drops the name
    name: Optional[str]


@dataclass(frozen=True, kw_only=True)
class ListSubscriptionsDto:
    status: Optional[SubscriptionStatus] = None
    search: Optional[str] = None
    user_id: Optional[int] = None
    sort: SubscriptionSort = SubscriptionSort.CREATED_AT
    descending: bool = True
    page: int = 1
    page_size: int = DEFAULT_PAGE_SIZE


@dataclass(frozen=True, kw_only=True)
class ChannelMembershipDto:
    telegram_id: int
    chat_id: int
    joined: bool


class ChannelMembershipAction(UpperStrEnum):
    PAUSED = auto()
    RESUMED = auto()
    REVOKED = auto()


@dataclass(frozen=True, kw_only=True)
class ChannelMembershipResultDto:
    user: UserDto
    action: ChannelMembershipAction
