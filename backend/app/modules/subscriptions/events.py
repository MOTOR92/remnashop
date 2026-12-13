from dataclasses import dataclass, field
from enum import auto
from typing import Any, ClassVar, Literal, Optional, TypeAlias

from app.core.enums import AddOnType, PurchaseType, SubscriptionStatus, UpperStrEnum
from app.core.events import (
    ActorEvent,
    ActorTargetEvent,
    BaseEvent,
    EventCategory,
    SystemEvent,
    UserEvent,
)

SubscriptionEditAction: TypeAlias = Literal[
    "delete",
    "delete_all_devices",
    "delete_device",
    "disable",
    "enable",
    "link_panel_user",
    "pull_from_panel",
    "push_to_panel",
    "refund_rollback",
    "reissue",
    "reset_traffic",
    "squads",
    "update",
]


class PanelSyncDirection(UpperStrEnum):
    FROM_PANEL = auto()
    TO_PANEL = auto()


StatusSyncSource: TypeAlias = Literal["admin_pull", "panel_sync", "webhook", "grace_sweep"]


@dataclass(frozen=True, kw_only=True)
class SubscriptionPurchasedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    plan_id: int
    purchase_type: PurchaseType
    # The paid order's idempotency key; None for trial/promocode/referral grants.
    payment_key: Optional[str] = None
    is_trial: bool = False
    # the days the term really holds
    added_days: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class SubscriptionRenewedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    duration_days: int
    # what the term really added
    added_days: Optional[int] = None
    payment_key: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class SubscriptionChangedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    previous_subscription_id: int
    previous_plan_snapshot: dict[str, Any]
    payment_key: Optional[str] = None
    # the new term's own days, without the credit carried over
    added_days: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class SubscriptionAddOnGrantedEvent(ActorTargetEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    addon_id: int
    addon_type: AddOnType
    amount: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionStatusSyncedEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    old_status: SubscriptionStatus
    new_status: SubscriptionStatus
    source: StatusSyncSource
    user_id: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class SubscriptionConfigSyncedEvent(SystemEvent):
    """The panel's limits, squads, tag or link were taken into the row."""

    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    source: StatusSyncSource
    changed_fields: list[str]
    removed_addon_types: list[AddOnType]
    user_id: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class PanelSyncStartedEvent(ActorEvent):
    """An admin started syncing every subscription with the panel."""

    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    direction: PanelSyncDirection
    # flags, and the squad replacements of a sync to the panel
    options: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, kw_only=True)
class PanelSyncCompletedEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    direction: PanelSyncDirection
    checked: int
    updated: int
    failed: int
    missing: int
    recreated: int = 0
    imported: int = 0
    users_created: int = 0
    deleted: int = 0


@dataclass(frozen=True, kw_only=True)
class SubscriptionExpiringEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    hours: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionExpiredEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionExpiryDisableWarningEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    # ISO 8601, as event payloads carry dates
    disable_at: str


@dataclass(frozen=True, kw_only=True)
class SubscriptionExpiryDisabledEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    user_id: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionGraceStartedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    # ISO 8601, as event payloads carry dates
    grace_until: str
    traffic_limit_mb: int
    reason: Literal["EXPIRED", "LIMITED"] = "EXPIRED"


@dataclass(frozen=True, kw_only=True)
class SubscriptionTrafficLimitedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionTrafficThresholdEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    # the panel's threshold reached, as a percentage of the limit; 0 in rows stored before it
    percent: int = 0


@dataclass(frozen=True, kw_only=True)
class SubscriptionExpiredAgoEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    hours: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionNotConnectedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    hours: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionFirstConnectedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionTrafficResetEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionRevokedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionDeviceAddedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    hwid: str
    platform: Optional[str] = None
    device_model: Optional[str] = None
    os_version: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class SubscriptionDeviceRemovedEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    hwid: str
    platform: Optional[str] = None
    device_model: Optional[str] = None
    os_version: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class TorrentBlockerReportEvent(UserEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    node_name: str
    destination: str
    blocked_until: str
    # 0 = blocked for good; defaulted: rows stored before the field still load
    block_duration_s: Optional[int] = None


@dataclass(frozen=True, kw_only=True)
class NodeConnectionLostEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.INFRASTRUCTURE
    node_name: str
    message: Optional[str] = None


@dataclass(frozen=True, kw_only=True)
class NodeConnectionRestoredEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.INFRASTRUCTURE
    node_name: str


@dataclass(frozen=True, kw_only=True)
class NodeTrafficReachedEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.INFRASTRUCTURE
    node_name: str


@dataclass(frozen=True, kw_only=True)
class NodeBillingDueEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.INFRASTRUCTURE
    provider: str
    node_name: str
    next_billing_at: str


@dataclass(frozen=True, kw_only=True)
class PanelStartedEvent(SystemEvent):
    category: ClassVar[EventCategory] = EventCategory.INFRASTRUCTURE


@dataclass(frozen=True, kw_only=True)
class PanelLoginFailedEvent(BaseEvent):
    category: ClassVar[EventCategory] = EventCategory.AUTH
    username: str
    user_agent: str


@dataclass(frozen=True, kw_only=True)
class PanelLoginSucceededEvent(BaseEvent):
    category: ClassVar[EventCategory] = EventCategory.AUTH
    username: str
    user_agent: str


@dataclass(frozen=True, kw_only=True)
class SubscriptionEditedEvent(ActorTargetEvent):
    """An admin's manual change to a subscription, outside any purchase."""

    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    action: SubscriptionEditAction
    subscription_id: int
    changed_fields: list[str] = field(default_factory=list)


@dataclass(frozen=True, kw_only=True)
class SubscriptionGrantedEvent(ActorTargetEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    plan_id: int
    duration_days: int


@dataclass(frozen=True, kw_only=True)
class SubscriptionPlanChangedByAdminEvent(ActorTargetEvent):
    category: ClassVar[EventCategory] = EventCategory.SUBSCRIPTION
    subscription_id: int
    previous_subscription_id: int
    previous_plan_snapshot: dict[str, Any]
    plan_id: int
    duration_days: Optional[int] = None
