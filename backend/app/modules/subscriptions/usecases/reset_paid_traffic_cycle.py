from datetime import datetime, timedelta
from typing import Final, Optional
from uuid import UUID

from remnapy import RemnawaveSDK
from remnapy.enums import UserStatus
from remnapy.models import UserResponseDto

from app.core.actor import Actor
from app.core.db.models.traffic_cycle_reset import TrafficCycleReset
from app.core.db.uow import UnitOfWork
from app.core.enums import SubscriptionStatus
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.subscriptions.dto import SubscriptionDto
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.panel import matches_paid_cycle
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.traffic_cycle_repository import TrafficCycleRepository
from app.modules.subscriptions.traffic_grid import reset_proof
from app.modules.users import UserRepository

_OBSERVATION_WINDOW: Final[timedelta] = timedelta(minutes=2)
_LIVE_STATUSES: Final[tuple[SubscriptionStatus, ...]] = (
    SubscriptionStatus.ACTIVE,
    SubscriptionStatus.LIMITED,
)


def _proof(panel: UserResponseDto, attempt: TrafficCycleReset, now: datetime) -> Optional[datetime]:
    return reset_proof(
        panel.last_traffic_reset_at,
        previous=attempt.previous_reset_at,
        attempted_at=attempt.attempted_at,
        due_at=attempt.due_at,
        now=now,
    )


class ResetPaidTrafficCycleUseCase(UseCase[int, str]):
    required_permission = None

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        traffic_cycle_repository: TrafficCycleRepository,
        user_repository: UserRepository,
        remnawave_sdk: RemnawaveSDK,
        uow: UnitOfWork,
        lifecycle_service: SubscriptionLifecycleService,
    ) -> None:
        self._subscriptions = subscription_repository
        self._cycles = traffic_cycle_repository
        self._users = user_repository
        self._sdk = remnawave_sdk
        self._uow = uow
        self._lifecycle = lifecycle_service

    async def _execute(self, actor: Actor, data: int) -> str:
        async with self._uow:
            subscription = await self._subscriptions.get_by_id(data)
        if not subscription.managed_traffic_cycle:
            return "unmanaged"
        async with profile_guard(self._subscriptions.session, subscription.remnawave_user_id):
            outcome, claim = await self._claim(data)
            if outcome not in ("attempted", "confirmed"):
                return outcome
            return await self.resume_claim(data, claim, outcome=outcome)

    async def resume_claim(
        self, subscription_id: int, claim: Optional[UUID], *, outcome: str
    ) -> str:
        # Caller holds profile_guard and has committed the claim. A lost
        # response is observed by the next run, not replayed.
        if outcome == "attempted" and not await self._observe_or_send(subscription_id, claim):
            return "waiting"
        return await self._finish(subscription_id)

    async def eligible(self, subscription: SubscriptionDto, now: datetime) -> bool:
        owner = await self._users.find_by_id(subscription.user_id)
        return bool(
            owner is not None
            and not owner.is_blocked
            and owner.deleted_at is None
            and subscription.status in _LIVE_STATUSES
            and not subscription.paused_by_channel_leave
            and not subscription.is_trial
            and subscription.effective_traffic_limit > 0
            and subscription.expire_at > now
            and subscription.grace_until is None
            and subscription.panel_restore_due_at is None
            and (
                subscription.plan_snapshot.traffic_reset_by_core
                or await self._subscriptions.is_paid(subscription.id)
            )
            and not await self._subscriptions.has_pending_cycle_renewal(
                subscription.remnawave_user_id
            )
        )

    @staticmethod
    def _same_attempt(subscription: SubscriptionDto, attempt: TrafficCycleReset) -> bool:
        return (
            subscription.id == attempt.subscription_id
            and subscription.user_id == attempt.owner_id
            and subscription.remnawave_user_id == attempt.remnawave_user_id
            and subscription.traffic_cycle_next_at == attempt.due_at
            and subscription.status is not SubscriptionStatus.DELETED
        )

    async def _claim(self, subscription_id: int) -> tuple[str, Optional[UUID]]:
        async with self._uow:
            subscription = await self._subscriptions.get_by_id_for_update(subscription_id)
            now = datetime_now()
            due = subscription.traffic_cycle_next_at
            if due is None or due > now or subscription.status is SubscriptionStatus.DELETED:
                return "not_due", None
            await self._cycles.mark_scan(subscription_id, now)
            attempt = await self._cycles.open_reset(subscription.remnawave_user_id)
            if attempt is not None:
                if attempt.state == "review":
                    return "review", None
                if not self._same_attempt(subscription, attempt):
                    await self._cycles.review(attempt, "subscription_changed")
                    return "review", None
                return attempt.state, None
            if not await self.eligible(subscription, now):
                return "ineligible", None

        panel = await self._sdk.users.get_user_by_id(subscription.remnawave_user_id)
        if not matches_paid_cycle(subscription, panel) or panel.status not in (
            UserStatus.ACTIVE,
            UserStatus.LIMITED,
        ):
            return "panel_drift", None

        async with self._uow:
            current = await self._subscriptions.get_by_id_for_update(subscription_id)
            now = datetime_now()
            if (
                current.traffic_cycle_next_at != due
                or current.user_id != subscription.user_id
                or not matches_paid_cycle(current, panel)
                or not await self.eligible(current, now)
            ):
                return "changed", None
            marker = panel.last_traffic_reset_at
            if marker is not None and (marker.utcoffset() is None or marker > now):
                return "invalid_reset_marker", None
            claim = await self._cycles.claim(
                subscription_id=current.id,
                panel_id=current.remnawave_user_id,
                owner_id=current.user_id,
                due=due,
                now=now,
                previous_reset=marker,
            )
            # A reset outside the journal may have been manual or grace-related.
            # Do not silently credit it as paid, or give another reset over it.
            if marker is not None and marker >= due:
                opened = await self._cycles.open_reset(current.remnawave_user_id)
                assert opened is not None
                await self._cycles.review(opened, "unattributed_reset")
                return "review", None
            return "attempted", claim

    async def _observe_or_send(self, subscription_id: int, claim: Optional[UUID]) -> bool:
        async with self._uow:
            subscription = await self._subscriptions.get_by_id_for_update(subscription_id)
        panel = await self._sdk.users.get_user_by_id(subscription.remnawave_user_id)
        async with self._uow:
            subscription = await self._subscriptions.get_by_id_for_update(subscription_id)
            attempt = await self._cycles.open_reset(subscription.remnawave_user_id)
            if attempt is None or not self._same_attempt(subscription, attempt):
                return False
            if attempt.state == "confirmed":
                return True
            if attempt.state != "attempted":
                return False
            now = datetime_now()
            if not matches_paid_cycle(subscription, panel):
                await self._cycles.review(attempt, "panel_config_changed")
                return False
            if proof := _proof(panel, attempt, now):
                await self._cycles.confirm(attempt, proof)
                return True
            if claim is None:
                if now >= attempt.attempted_at + _OBSERVATION_WINDOW:
                    await self._cycles.review(attempt, "outcome_unconfirmed")
                return False
            if (
                claim != attempt.id
                or not await self.eligible(subscription, now)
                or panel.status not in (UserStatus.ACTIVE, UserStatus.LIMITED)
                or panel.last_traffic_reset_at != attempt.previous_reset_at
                or now >= attempt.attempted_at + _OBSERVATION_WINDOW
            ):
                await self._cycles.review(attempt, "admission_changed")
                return False

        # The claim was committed before this non-idempotent request. A later
        # invocation can only observe it, even if the request lost its response.
        await self._sdk.users.reset_user_traffic(subscription.remnawave_user_id)
        return await self._observe_or_send(subscription_id, None)

    async def _finish(self, subscription_id: int) -> str:
        async with self._uow:
            subscription = await self._subscriptions.get_by_id_for_update(subscription_id)
        panel = await self._sdk.users.get_user_by_id(subscription.remnawave_user_id)
        async with self._uow:
            subscription = await self._subscriptions.get_by_id_for_update(subscription_id)
            attempt = await self._cycles.open_reset(subscription.remnawave_user_id)
            if (
                attempt is None
                or attempt.state != "confirmed"
                or not self._same_attempt(subscription, attempt)
            ):
                return "waiting"
            if (
                subscription.grace_until is not None
                or subscription.panel_restore_due_at is not None
                or not matches_paid_cycle(subscription, panel)
            ):
                await self._cycles.review(attempt, "paid_projection_mismatch")
                return "review"
            if (
                attempt.confirmed_at is None
                or panel.last_traffic_reset_at is None
                or panel.last_traffic_reset_at != attempt.confirmed_at
            ):
                await self._cycles.review(attempt, "reset_proof_regressed")
                return "review"
            now = datetime_now()
            if panel.status in (UserStatus.ACTIVE, UserStatus.LIMITED) and await self.eligible(
                subscription, now
            ):
                await self._lifecycle.sync_status(subscription.id, SubscriptionStatus(panel.status))
            await self._cycles.complete(attempt, now)
            return "applied"
