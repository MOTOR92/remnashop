from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Optional

from app.core.enums import TransactionStatus

RenewalResolutionAction = Literal["verify", "restore_expiry", "disable_expired"]


@dataclass(frozen=True, kw_only=True)
class PendingRenewal:
    order_id: int
    subscription_id: int
    owner_id: int
    panel_id: int
    order_status: TransactionStatus
    claimed_at: datetime
    pinned_expire_at: datetime
    added_days: Optional[int]
    paid_expire_at: datetime
    has_committed_term: bool
    identity_matches: bool


@dataclass(frozen=True, kw_only=True)
class RenewalRecoveryCommand:
    order_id: int
    action: Optional[RenewalResolutionAction] = None
    expected_claim_at: Optional[datetime] = None
    expected_pinned_expire_at: Optional[datetime] = None
    expected_panel_expire_at: Optional[datetime] = None
    expected_panel_status: Optional[str] = None
    expected_reset_at: Optional[datetime] = None
    expected_used_bytes: Optional[int] = None
    no_inflight: bool = False
    reason: str = ""


@dataclass(frozen=True, kw_only=True)
class RenewalPanelEvidence:
    expire_at: datetime
    status: str
    reset_at: Optional[datetime]
    used_bytes: int


@dataclass(frozen=True, kw_only=True)
class RenewalRecoveryResult:
    order_id: int
    outcome: str
    pending: Optional[PendingRenewal] = None
    panel: Optional[RenewalPanelEvidence] = None
    available_action: Optional[RenewalResolutionAction] = None
    blocker: Optional[str] = None
