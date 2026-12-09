from datetime import datetime, timedelta
from typing import Final, Optional

from remnapy import RemnawaveSDK
from remnapy.enums import UserStatus
from remnapy.models import UserResponseDto

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.enums import SubscriptionStatus
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.subscriptions.dto import SubscriptionDto
from app.modules.subscriptions.panel import matches_paid_cycle
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.traffic_cycle_operations import (
    ReviewTrafficCycleDto,
    TrafficCycleReview,
    TrafficCycleReviewResult,
)
from app.modules.subscriptions.traffic_cycle_repository import TrafficCycleRepository
from app.modules.subscriptions.traffic_grid import reset_proof
from app.modules.subscriptions.usecases.reset_paid_traffic_cycle import ResetPaidTrafficCycleUseCase

_RETRY_WAIT: Final[timedelta] = timedelta(minutes=2)


class ListTrafficCycleReviewsUseCase(UseCase[int, list[TrafficCycleReview]]):
    required_permission = None

    def __init__(self, traffic_cycle_repository: TrafficCycleRepository, uow: UnitOfWork) -> None:
        self._cycles = traffic_cycle_repository
        self._uow = uow

    async def _execute(self, actor: Actor, data: int) -> list[TrafficCycleReview]:
        if not 1 <= data <= 1000:
            raise ValueError("Review list limit must be between 1 and 1000")
        async with self._uow:
            return await self._cycles.list_reviews(data)


def _same_cycle(subscription: SubscriptionDto, review: TrafficCycleReview) -> bool:
    return (
        subscription.id == review.subscription_id
        and subscription.remnawave_user_id == review.panel_id
        and subscription.user_id == review.owner_id
        and subscription.traffic_cycle_next_at == review.due_at
        and subscription.status is not SubscriptionStatus.DELETED
        and subscription.managed_traffic_cycle
        and subscription.grace_until is None
        and subscription.panel_restore_due_at is None
    )


def _accept_marker(review: TrafficCycleReview, marker: Optional[datetime], now: datetime) -> bool:
    if marker is None or marker.utcoffset() is None or marker > now:
        return False
    if review.confirmed_at is not None:
        return marker == review.confirmed_at
    if review.failure_code == "unattributed_reset":
        # Explicit adoption only: the observed reset existed before our claim.
        return marker == review.previous_reset_at and marker >= review.due_at
    return (
        reset_proof(
            marker,
            previous=review.previous_reset_at,
            attempted_at=review.attempted_at,
            due_at=review.due_at,
            now=now,
        )
        is not None
    )


def _validate_resolution(data: ReviewTrafficCycleDto, review: TrafficCycleReview) -> None:
    if review.state != "review":
        raise ValueError("Reset is no longer in review")
    if data.action == "inspect":
        return
    if data.expected_attempted_at != review.attempted_at:
        raise ValueError("The reviewed attempt changed; inspect it again")
    if not 8 <= len(data.reason.strip()) <= 500:
        raise ValueError("A documented reason of 8 to 500 characters is required")
    if data.action in ("retry", "retire") and not data.no_inflight:
        raise ValueError("Verify the old request cannot still execute before resolving it")
    if data.action == "retry" and not data.verified_not_applied:
        raise ValueError("Independent evidence that the old reset did not execute is required")


class ResolveTrafficCycleResetUseCase(UseCase[ReviewTrafficCycleDto, TrafficCycleReviewResult]):
    required_permission = None

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        traffic_cycle_repository: TrafficCycleRepository,
        remnawave_sdk: RemnawaveSDK,
        reset_paid_traffic_cycle_use_case: ResetPaidTrafficCycleUseCase,
        uow: UnitOfWork,
    ) -> None:
        self._subscriptions = subscription_repository
        self._cycles = traffic_cycle_repository
        self._sdk = remnawave_sdk
        self._reset = reset_paid_traffic_cycle_use_case
        self._uow = uow

    async def _execute(self, actor: Actor, data: ReviewTrafficCycleDto) -> TrafficCycleReviewResult:
        async with self._uow:
            review = await self._cycles.get_review(data.attempt_id)
        if review is None:
            raise ValueError("Quota reset attempt not found")
        async with profile_guard(self._subscriptions.session, review.panel_id):
            return await self._resolve(data, review)

    async def _resolve(
        self, data: ReviewTrafficCycleDto, review: TrafficCycleReview
    ) -> TrafficCycleReviewResult:
        async with self._uow:
            current = await self._cycles.get_review(review.attempt_id)
            if current is None:
                raise ValueError("Quota reset attempt no longer exists")
            review = current
            _validate_resolution(data, review)
        panel = await self._sdk.users.get_user_by_id(review.panel_id)
        marker = panel.last_traffic_reset_at
        async with self._uow:
            subscription = await self._subscriptions.get_by_id_for_update(review.subscription_id)
            attempt = await self._cycles.open_reset(review.panel_id)
            if attempt is None or self._cycles.review_snapshot(attempt) != review:
                raise ValueError("The reviewed attempt changed; inspect it again")
            now = datetime_now()
            matches = _same_cycle(subscription, review) and matches_paid_cycle(subscription, panel)
            retry_eligible = await self._retry_eligible(subscription, review, panel, matches, now)
            if data.action == "inspect":
                return _result(review, "review", panel, matches, retry_eligible)
            if not matches or data.expected_reset_at != marker:
                raise ValueError("Panel evidence or paid projection changed; inspect it again")
            self._validate_action(data, subscription, review, panel, retry_eligible, now)
            await self._cycles.resolve_review(
                attempt, action=data.action, marker=marker, reason=data.reason.strip(), now=now
            )
        # The resolution and any renewed claim are committed. Only this
        # invocation can send the authorized retry. Replays merely observe.
        outcome = await self._finish_resolution(data, review)
        async with self._uow:
            latest = await self._cycles.get_review(review.attempt_id)
        if latest is None:
            raise ValueError("Resolved quota attempt no longer exists")
        # The returned counter is the observed pre-resolution evidence; the journal
        # reports the final state. A subsequent inspection may refresh the panel.
        return _result(latest, outcome, panel, matches, False)

    async def _retry_eligible(
        self,
        subscription: SubscriptionDto,
        review: TrafficCycleReview,
        panel: UserResponseDto,
        matches: bool,
        now: datetime,
    ) -> bool:
        return (
            matches
            and review.confirmed_at is None
            and review.failure_code in ("outcome_unconfirmed", "admission_changed")
            and panel.last_traffic_reset_at == review.previous_reset_at
            and panel.status in (UserStatus.ACTIVE, UserStatus.LIMITED)
            and now >= review.attempted_at + _RETRY_WAIT
            and await self._reset.eligible(subscription, now)
        )

    @staticmethod
    def _validate_action(
        data: ReviewTrafficCycleDto,
        subscription: SubscriptionDto,
        review: TrafficCycleReview,
        panel: UserResponseDto,
        retry_eligible: bool,
        now: datetime,
    ) -> None:
        marker = panel.last_traffic_reset_at
        if data.action == "accept":
            if not _accept_marker(review, marker, now):
                raise ValueError("No matching reset evidence to accept")
        elif data.action == "retry":
            if not retry_eligible:
                raise ValueError("Retry is unsafe: the old reset may have landed or access changed")
        elif data.action == "retire":
            if (
                subscription.expire_at > now
                or panel.expire_at > now
                or now < review.attempted_at + _RETRY_WAIT
                or panel.status not in (UserStatus.EXPIRED, UserStatus.DISABLED)
            ):
                raise ValueError("Only an expired, inactive entitlement can be retired")
        else:
            raise ValueError("Unknown quota resolution action")

    async def _finish_resolution(
        self, data: ReviewTrafficCycleDto, review: TrafficCycleReview
    ) -> str:
        if data.action == "retire":
            return "retired"
        if data.action == "accept":
            return await self._reset.resume_claim(review.subscription_id, None, outcome="confirmed")
        return await self._reset.resume_claim(
            review.subscription_id, review.attempt_id, outcome="attempted"
        )


def _result(
    review: TrafficCycleReview,
    outcome: str,
    panel: UserResponseDto,
    matches: bool,
    retry_eligible: bool,
) -> TrafficCycleReviewResult:
    return TrafficCycleReviewResult(
        attempt=review,
        outcome=outcome,
        observed_reset_at=panel.last_traffic_reset_at,
        used_traffic_bytes=int(panel.used_traffic_bytes),
        projection_matches=matches,
        retry_eligible=retry_eligible,
    )
