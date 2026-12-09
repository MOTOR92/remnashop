from datetime import datetime
from decimal import Decimal
from typing import Any, Literal, Optional
from uuid import UUID

from pydantic import BaseModel, Field, computed_field, field_validator
from remnapy.enums import TrafficLimitStrategy

from app.core.constants import PANEL_TAG_MAX_LENGTH, PANEL_TAG_PATTERN
from app.core.dto import ResponseModel
from app.core.enums import (
    AddOnType,
    CreditSegmentKind,
    Currency,
    Locale,
    PlanBadge,
    PlanType,
    SubscriptionStatus,
)
from app.core.security.connect_signature import sign_subscription_url
from app.core.utils.telegram_text import PREMIUM_EMOJI_RE
from app.modules.subscriptions.dto import (
    GetAvailableTrialDto,
    PanelCandidateState,
    PanelMatch,
    PlanSnapshot,
    SubscriptionDto,
)
from app.modules.subscriptions.events import PanelSyncDirection
from app.modules.subscriptions.plan_snapshot_response import PlanSnapshotResponse


class AddOnEntitlementResponse(ResponseModel):
    subscription_id: int
    addon_id: Optional[int] = None
    type: AddOnType
    amount: int
    granted_at: datetime


class SubscriptionResponse(ResponseModel):
    id: int
    user_id: int
    remnawave_user_id: int
    status: SubscriptionStatus
    is_trial: bool
    traffic_limit: int
    device_limit: int
    effective_traffic_limit: int
    effective_device_limit: int
    traffic_limit_strategy: TrafficLimitStrategy
    tag: Optional[str] = None
    internal_squads: list[UUID]
    external_squad: Optional[UUID] = None
    expire_at: datetime
    grace_until: Optional[datetime] = None
    managed_traffic_cycle: bool = False
    traffic_reset_at: Optional[datetime] = None
    # set while DISABLED by the expiry rule rather than by an admin
    expiry_disabled_at: Optional[datetime] = None
    is_unlimited: bool
    created_at: Optional[datetime] = None
    first_connected_at: Optional[datetime] = None
    url: str
    plan_snapshot: PlanSnapshotResponse
    device_single_reset_at: Optional[datetime] = None
    device_all_reset_at: Optional[datetime] = None
    link_reset_at: Optional[datetime] = None
    addon_entitlements: list[AddOnEntitlementResponse]

    @field_validator("plan_snapshot", mode="before")
    @classmethod
    def _snapshot_as_json(cls, value: Any) -> Any:
        return value.to_json() if isinstance(value, PlanSnapshot) else value


class CreditSegmentResponse(ResponseModel):
    id: int
    kind: CreditSegmentKind
    paid: Decimal
    currency: Currency
    seconds: int
    ends_at: Optional[datetime]
    replaced_expire_at: Optional[datetime]
    superseded_by_id: Optional[int]
    created_at: datetime


class SubscriptionDetailResponse(SubscriptionResponse):
    # from the panel; None when it is unreachable or hasn't seen the client
    used_traffic: Optional[int] = None  # bytes
    online_at: Optional[datetime] = None
    sub_last_opened_at: Optional[datetime] = None
    sub_last_user_agent: Optional[str] = None
    # what the term was paid with, the plan change credit counted from it
    credit_segments: list[CreditSegmentResponse] = Field(default_factory=list)


class SubscriptionListItemResponse(SubscriptionResponse):
    # None once the account is deleted
    user_name: Optional[str] = None


class SubscriptionPageResponse(ResponseModel):
    items: list[SubscriptionListItemResponse]
    total: int


class SubscriptionListStatsResponse(ResponseModel):
    paid_active: int
    active_trials: int
    expiring: int
    expiring_urgent: int
    limited: int
    disabled: int
    paying: int
    paying_never_connected: int


class SubscriptionSquadsRequest(BaseModel):
    internal_squads: list[UUID] = Field(default_factory=list)
    external_squad: Optional[UUID] = None


class UpdateSubscriptionRequest(BaseModel):
    tag: Optional[str] = Field(
        default=None, max_length=PANEL_TAG_MAX_LENGTH, pattern=PANEL_TAG_PATTERN
    )
    traffic_limit: Optional[int] = Field(default=None, ge=0)
    device_limit: Optional[int] = Field(default=None, ge=0)
    traffic_limit_strategy: Optional[TrafficLimitStrategy] = None
    expire_at: Optional[datetime] = None
    # needs SUBSCRIPTIONS_SQUADS_MANAGE too; left out, the squads stay as they are
    squads: Optional[SubscriptionSquadsRequest] = None


class DeletedSubscriptionsResponse(ResponseModel):
    deleted: int


class GrantSubscriptionRequest(BaseModel):
    user_id: int
    plan_id: int
    # 0 is unlimited
    duration_days: int = Field(ge=0, le=36500)


class ChangeSubscriptionPlanRequest(BaseModel):
    plan_id: int
    # 0 is unlimited, none keeps the current expiry
    duration_days: Optional[int] = Field(default=None, ge=0, le=36500)


class DeviceResponse(ResponseModel):
    hwid: str
    name: Optional[str] = None
    platform: Optional[str] = None
    os_version: Optional[str] = None
    device_model: Optional[str] = None
    app: Optional[str] = None
    user_agent: Optional[str] = None
    created_at: datetime
    last_fetched_at: datetime


class RenameDeviceRequest(BaseModel):
    name: str


class DeviceListResponse(ResponseModel):
    items: list[DeviceResponse]
    total: int


class PublicPlanPriceResponse(ResponseModel):
    currency: Currency
    # 0 only for a free trial plan opened by its code
    price: Decimal = Field(ge=0)
    # the price with the plan's running promotion off it, absent while there is none
    discounted_price: Optional[Decimal] = None


class PublicPlanDurationResponse(ResponseModel):
    # 0 is unlimited
    days: int = Field(ge=0)
    order_index: int = 0
    prices: list[PublicPlanPriceResponse]


class PublicPlanResponse(ResponseModel):
    id: int
    name: str
    # `[glyph](emoji:id)` kept, for a cabinet that draws the thumbnails
    description_markup: Optional[str] = Field(default=None, validation_alias="description")
    badge: Optional[PlanBadge] = None
    type: PlanType
    traffic_limit_strategy: TrafficLimitStrategy
    traffic_limit: int
    device_limit: int
    is_trial: bool
    order_index: int
    durations: list[PublicPlanDurationResponse]
    discount_percent: int = 0
    discount_ends_at: Optional[datetime] = None
    icon_emoji_id: Optional[str] = None
    icon_emoji_fallback: Optional[str] = None

    # a cabinet that can't draw a Telegram premium emoji shows its glyph
    @computed_field  # type: ignore[prop-decorator]
    @property
    def description(self) -> Optional[str]:
        if self.description_markup is None:
            return None
        return PREMIUM_EMOJI_RE.sub(r"\1", self.description_markup)


class PublicPlanListResponse(ResponseModel):
    items: list[PublicPlanResponse]
    total: int
    anchor_currency: Currency


class OwnSubscriptionResponse(ResponseModel):
    id: int
    status: SubscriptionStatus
    is_trial: bool
    expire_at: datetime
    grace_until: Optional[datetime] = None
    managed_traffic_cycle: bool = False
    traffic_reset_at: Optional[datetime] = None
    is_unlimited: bool
    url: str
    effective_traffic_limit: int
    effective_device_limit: int
    traffic_limit_strategy: TrafficLimitStrategy
    plan_name: str
    plan_icon_emoji_id: Optional[str] = None
    plan_icon_emoji_fallback: Optional[str] = None
    plan_id: int
    # the terms it was sold with: a renewal moves it to the plan's current ones
    plan_traffic_limit: int
    plan_device_limit: int
    plan_traffic_limit_strategy: TrafficLimitStrategy
    device_all_reset_at: Optional[datetime] = None
    link_reset_at: Optional[datetime] = None
    used_traffic: Optional[int] = None  # bytes; None when the panel is unreachable
    paused_by_channel_leave: bool
    external_squad: Optional[UUID] = None
    # vouches for `url` to the cabinet's public deep link page (core/security/connect_signature)
    connect_signature: str

    @classmethod
    def from_dto(
        cls,
        subscription: SubscriptionDto,
        *,
        secret: str,
        locale: Locale,
        used_traffic: Optional[int] = None,
    ) -> "OwnSubscriptionResponse":
        return cls.model_validate(
            {
                **subscription.model_dump(),
                # the expiry rule's switch-off is an expired subscription to renew, to the cabinet
                "status": subscription.customer_status,
                "managed_traffic_cycle": subscription.managed_traffic_cycle,
                "traffic_reset_at": subscription.traffic_reset_at,
                "is_unlimited": subscription.is_unlimited,
                "plan_name": subscription.plan_snapshot.display_name(locale),
                "plan_icon_emoji_id": subscription.plan_snapshot.icon_emoji_id,
                "plan_icon_emoji_fallback": subscription.plan_snapshot.icon_emoji_fallback,
                "plan_id": subscription.plan_snapshot.plan_id,
                "plan_traffic_limit": subscription.plan_snapshot.traffic_limit,
                "plan_device_limit": subscription.plan_snapshot.device_limit,
                "plan_traffic_limit_strategy": subscription.plan_snapshot.traffic_limit_strategy,
                "used_traffic": used_traffic,
                "connect_signature": sign_subscription_url(subscription.url, secret),
            }
        )


class OwnSubscriptionListResponse(ResponseModel):
    items: list[OwnSubscriptionResponse]
    total: int


class TrialResponse(ResponseModel):
    is_available: bool
    plan_id: Optional[int] = None
    plan_name: Optional[str] = None
    duration_days: Optional[int] = None
    # a paid trial is bought through checkout with plan_id, not activated
    is_free: bool = True
    price: Optional[Decimal] = None
    currency: Optional[Currency] = None
    # the one duration in every currency, for the checkout's gateway choice
    prices: list[PublicPlanPriceResponse] = Field(default_factory=list)

    @classmethod
    def from_dto(cls, trial: GetAvailableTrialDto, *, locale: Locale) -> "TrialResponse":
        if trial.plan is None:
            return cls(is_available=False)
        return cls(
            is_available=trial.is_trial_available,
            plan_id=trial.plan.id,
            plan_name=trial.plan.display_name(locale),
            duration_days=trial.duration_days,
            is_free=trial.is_free,
            price=trial.price,
            currency=trial.currency,
            prices=[
                PublicPlanPriceResponse(currency=item.currency, price=item.price)
                for item in trial.prices
            ],
        )


class PanelSyncResultResponse(ResponseModel):
    direction: PanelSyncDirection
    checked: int
    updated: int
    failed: int
    missing: int
    recreated: int
    imported: int
    users_created: int
    deleted: int
    over_limit: int
    finished_at: datetime


class PanelSyncPullRequest(BaseModel):
    adopt_unnamed: bool = True
    respect_subscription_limit: bool = True
    create_users: bool = False


class PanelSyncPushRequest(BaseModel):
    recreate_missing: bool = True
    delete_orphans: bool = True
    # a squad gone from the panel -> its replacement, null drops it
    squad_replacements: dict[UUID, Optional[UUID]] = Field(default_factory=dict)


class LinkPanelUserRequest(BaseModel):
    remnawave_user_id: int
    respect_subscription_limit: bool = True


class PushToPanelRequest(BaseModel):
    # a squad gone from the panel -> its replacement, null drops it
    squad_replacements: dict[UUID, Optional[UUID]] = Field(default_factory=dict)


class MissingSquadResponse(ResponseModel):
    uuid: UUID
    kind: Literal["internal", "external"]
    subscriptions: int


class MissingSquadListResponse(ResponseModel):
    items: list[MissingSquadResponse]
    total: int


class PanelSyncDirectionStatusResponse(ResponseModel):
    direction: PanelSyncDirection
    running: bool
    last: Optional[PanelSyncResultResponse] = None


class PanelSyncStatusResponse(ResponseModel):
    from_panel: PanelSyncDirectionStatusResponse
    to_panel: PanelSyncDirectionStatusResponse


class PanelFieldDiffResponse(ResponseModel):
    field: str
    shop: str
    panel: str


class PanelSquadResponse(ResponseModel):
    uuid: UUID
    name: str
    kind: Literal["internal", "external"]


class PanelSquadListResponse(ResponseModel):
    items: list[PanelSquadResponse]
    total: int


class SubscriptionPanelDiffResponse(ResponseModel):
    subscription_id: int
    missing_in_panel: bool
    fields: list[PanelFieldDiffResponse]
    missing_squads: list[MissingSquadResponse]


class UserPanelSubscriptionResponse(ResponseModel):
    subscription: SubscriptionResponse
    diff: SubscriptionPanelDiffResponse


class PanelCandidateResponse(ResponseModel):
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
    linked_user_id: Optional[int]
    linked_subscription_id: Optional[int]
    plan_name: str


class UserPanelCandidatesResponse(ResponseModel):
    subscriptions: list[UserPanelSubscriptionResponse]
    candidates: list[PanelCandidateResponse]
