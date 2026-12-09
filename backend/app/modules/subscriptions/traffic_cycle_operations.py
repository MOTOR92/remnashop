from dataclasses import dataclass
from datetime import datetime
from typing import Literal, Optional
from uuid import UUID


@dataclass(frozen=True, kw_only=True)
class TrafficCycleReview:
    attempt_id: UUID
    subscription_id: int
    owner_id: int
    panel_id: int
    due_at: datetime
    attempted_at: datetime
    previous_reset_at: Optional[datetime]
    confirmed_at: Optional[datetime]
    state: str
    failure_code: Optional[str]


@dataclass(frozen=True, kw_only=True)
class ReviewTrafficCycleDto:
    attempt_id: UUID
    action: Literal["inspect", "accept", "retry", "retire"] = "inspect"
    expected_attempted_at: Optional[datetime] = None
    expected_reset_at: Optional[datetime] = None
    reason: str = ""
    no_inflight: bool = False
    verified_not_applied: bool = False


@dataclass(frozen=True, kw_only=True)
class TrafficCycleReviewResult:
    attempt: TrafficCycleReview
    outcome: str
    observed_reset_at: Optional[datetime]
    used_traffic_bytes: int
    projection_matches: bool
    retry_eligible: bool
