import math
from datetime import datetime
from typing import Optional

from remnapy import RemnawaveSDK
from remnapy.enums import TrafficLimitStrategy, UserStatus
from remnapy.models import UpdateUserRequestDto, UserResponseDto

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.enums import SubscriptionStatus
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now, truncate_to_ms
from app.modules.settings import GraceSettingsDto, SettingsRepository
from app.modules.subscriptions.dto import SubscriptionDto
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.panel import drop_connections, matches_paid_cycle
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.renewal_recovery_dto import (
    PendingRenewal,
    RenewalPanelEvidence,
    RenewalRecoveryCommand,
    RenewalRecoveryResult,
    RenewalResolutionAction,
)
from app.modules.subscriptions.renewal_recovery_repository import (
    TERMINAL_RENEWAL_STATUSES,
    RenewalRecoveryRepository,
)
from app.modules.subscriptions.repository import SubscriptionRepository


class ListTerminalRenewalsUseCase(UseCase[int, list[PendingRenewal]]):
    required_permission = None

    def __init__(
        self, renewal_recovery_repository: RenewalRecoveryRepository, uow: UnitOfWork
    ) -> None:
        self._recovery = renewal_recovery_repository
        self._uow = uow

    async def _execute(self, actor: Actor, data: int) -> list[PendingRenewal]:
        if not 1 <= data <= 1000:
            raise ValueError("Renewal list limit must be between 1 and 1000")
        async with self._uow:
            result = []
            for order_id in await self._recovery.list_order_ids(data):
                pending = await self._recovery.pending(order_id)
                if pending is not None:
                    result.append(pending)
            return result


def _evidence(panel: UserResponseDto) -> RenewalPanelEvidence:
    used = panel.used_traffic_bytes
    if not math.isfinite(used) or not 0 <= used <= 2**53 - 1 or int(used) != used:
        raise ValueError("Cannot verify the panel's traffic counter")
    return RenewalPanelEvidence(
        expire_at=panel.expire_at,
        status=panel.status.value,
        reset_at=panel.last_traffic_reset_at,
        used_bytes=int(used),
    )


def _projection_matches(
    sub: SubscriptionDto, panel: UserResponseDto, grace: Optional[GraceSettingsDto]
) -> bool:
    # Ignore expiry here; the action selector checks it independently.
    if sub.grace_until is None:
        return matches_paid_cycle(sub.model_copy(update={"expire_at": panel.expire_at}), panel)
    return (
        grace is not None
        and sub.grace_traffic_limit_bytes is not None
        and panel.id == sub.remnawave_user_id
        and panel.subscription_url == sub.url
        and panel.traffic_limit_strategy is TrafficLimitStrategy.NO_RESET
        and panel.traffic_limit_bytes == sub.grace_traffic_limit_bytes
        and (panel.hwid_device_limit or 0) == sub.effective_device_limit
        and {s.uuid for s in panel.active_internal_squads}
        == set(grace.internal_squads or sub.internal_squads)
        and panel.external_squad_uuid == (grace.external_squad or sub.external_squad)
        and panel.tag == (grace.tag or sub.tag)
    )


def _status_matches(
    sub: SubscriptionDto, panel: UserResponseDto, end: datetime, now: datetime
) -> bool:
    if sub.status is SubscriptionStatus.DISABLED:
        return panel.status is UserStatus.DISABLED
    if end <= now:
        return panel.status is UserStatus.EXPIRED
    return panel.status in (UserStatus.ACTIVE, UserStatus.LIMITED)


def _available_action(
    pending: PendingRenewal,
    sub: SubscriptionDto,
    panel: UserResponseDto,
    grace: Optional[GraceSettingsDto],
    now: datetime,
) -> Optional[RenewalResolutionAction]:
    if not _projection_matches(sub, panel, grace) or (
        sub.traffic_cycle_last_reset_at is not None
        and (
            panel.last_traffic_reset_at is None
            or panel.last_traffic_reset_at < sub.traffic_cycle_last_reset_at
        )
    ):
        return None
    expected_end = sub.grace_until or sub.expire_at
    if truncate_to_ms(panel.expire_at) == truncate_to_ms(expected_end):
        if _status_matches(sub, panel, expected_end, now):
            return "verify"
        return None
    # Do not silently overwrite an unrelated extension or shortened term.
    if truncate_to_ms(panel.expire_at) != truncate_to_ms(pending.pinned_expire_at):
        return None
    if expected_end > now and _status_matches(sub, panel, expected_end, now):
        return "restore_expiry"
    if sub.grace_until is None and sub.expire_at <= now and not sub.is_unlimited:
        return "disable_expired"
    return None


def _validate_command(
    data: RenewalRecoveryCommand, pending: PendingRenewal, panel: RenewalPanelEvidence
) -> None:
    if not data.no_inflight:
        raise ValueError("Verify that the old panel request cannot still execute")
    if not 8 <= len(data.reason.strip()) <= 500:
        raise ValueError("A documented reason of 8 to 500 characters is required")
    if (
        data.expected_claim_at != pending.claimed_at
        or data.expected_pinned_expire_at != pending.pinned_expire_at
        or data.expected_panel_expire_at != panel.expire_at
        or data.expected_panel_status != panel.status
        or data.expected_reset_at != panel.reset_at
        or data.expected_used_bytes is None
        or data.expected_used_bytes < 0
        or panel.used_bytes < data.expected_used_bytes
    ):
        raise ValueError("Renewal evidence changed; inspect it again")


def _blocker(pending: PendingRenewal) -> Optional[str]:
    if pending.order_status not in TERMINAL_RENEWAL_STATUSES:
        return "order_not_terminal"
    if pending.has_committed_term:
        return "order_has_committed_term"
    if not pending.identity_matches:
        return "identity_mismatch"
    return None


class RecoverTerminalRenewalUseCase(UseCase[RenewalRecoveryCommand, RenewalRecoveryResult]):
    required_permission = None

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        renewal_recovery_repository: RenewalRecoveryRepository,
        settings_repository: SettingsRepository,
        remnawave_sdk: RemnawaveSDK,
        lifecycle_service: SubscriptionLifecycleService,
        uow: UnitOfWork,
    ) -> None:
        self._subscriptions = subscription_repository
        self._recovery = renewal_recovery_repository
        self._settings = settings_repository
        self._sdk = remnawave_sdk
        self._lifecycle = lifecycle_service
        self._uow = uow

    async def _execute(self, actor: Actor, data: RenewalRecoveryCommand) -> RenewalRecoveryResult:
        async with self._uow:
            pending = await self._recovery.pending(data.order_id)
            if pending is None:
                if (
                    data.expected_claim_at is not None
                    and data.expected_pinned_expire_at is not None
                    and await self._recovery.was_resolved(
                        data.order_id, data.expected_claim_at, data.expected_pinned_expire_at
                    )
                ):
                    return RenewalRecoveryResult(order_id=data.order_id, outcome="already_resolved")
                raise ValueError("No matching unresolved managed renewal")
        async with profile_guard(self._subscriptions.session, pending.panel_id):
            return await self._recover(data, pending)

    async def _recover(
        self, data: RenewalRecoveryCommand, initial: PendingRenewal
    ) -> RenewalRecoveryResult:
        async with self._uow:
            # Keep order and claim locked during any repair, so late provider
            # confirmation cannot race the reversal of its uncommitted expiry.
            pending = await self._recovery.pending(data.order_id, lock=data.action is not None)
            if pending != initial:
                raise ValueError("Renewal changed; inspect it again")
            assert pending is not None
            sub = await self._subscriptions.get_by_id_for_update(pending.subscription_id)
            grace = (
                await self._settings.get_grace_settings() if sub.grace_until is not None else None
            )
            blocker = _blocker(pending)
            if blocker is not None:
                return self._held(data, pending, blocker)
            panel = await self._sdk.users.get_user_by_id(pending.panel_id)
            before = _evidence(panel)
            available = _available_action(pending, sub, panel, grace, datetime_now())
            if data.action is None:
                return RenewalRecoveryResult(
                    order_id=data.order_id,
                    outcome="ready" if available else "held",
                    pending=pending,
                    panel=before,
                    available_action=available,
                    blocker=None if available else "projection_mismatch",
                )
            _validate_command(data, pending, before)
            if available != data.action:
                raise ValueError("Requested action does not match the current paid projection")
            after = await self._repair(sub, pending, before, grace, data.action)
            await self._recovery.release(
                pending,
                before=before,
                after=after,
                action=data.action,
                reason=data.reason.strip(),
                now=datetime_now(),
            )
            return RenewalRecoveryResult(
                order_id=data.order_id, outcome="resolved", pending=pending, panel=after
            )

    @staticmethod
    def _held(
        data: RenewalRecoveryCommand, pending: PendingRenewal, blocker: str
    ) -> RenewalRecoveryResult:
        if data.action is not None:
            raise ValueError(blocker)
        return RenewalRecoveryResult(
            order_id=data.order_id, outcome="held", pending=pending, blocker=blocker
        )

    async def _repair(
        self,
        sub: SubscriptionDto,
        pending: PendingRenewal,
        before: RenewalPanelEvidence,
        grace: Optional[GraceSettingsDto],
        action: RenewalResolutionAction,
    ) -> RenewalPanelEvidence:
        if action == "restore_expiry":
            await self._sdk.users.update_user(
                UpdateUserRequestDto(
                    id=pending.panel_id, expire_at=sub.grace_until or sub.expire_at
                )
            )
        elif action == "disable_expired" and before.status != UserStatus.DISABLED.value:
            # A past expireAt is refused by the panel. Keep the true paid expiry
            # locally and shut off the unpaid extension, rather than invent days.
            await self._sdk.users.disable_user(pending.panel_id)
            await drop_connections(self._sdk, pending.panel_id)
        panel = await self._sdk.users.get_user_by_id(pending.panel_id)
        after = _evidence(panel)
        if after.reset_at != before.reset_at or after.used_bytes < before.used_bytes:
            raise ValueError("Traffic evidence changed during renewal repair")
        expected_action = _available_action(pending, sub, panel, grace, datetime_now())
        if action == "disable_expired":
            if expected_action != "disable_expired" or panel.status is not UserStatus.DISABLED:
                raise ValueError("Expired extension is not confirmed disabled")
            # This is expiry enforcement, not an admin ban. Keep a pre-existing
            # manual disable intact. A later paid renewal can turn the rule off.
            if sub.status is not SubscriptionStatus.DISABLED:
                now = datetime_now()
                await self._lifecycle.sync_status(sub.id, SubscriptionStatus.DISABLED)
                await self._subscriptions.set_expiry_disabled_at(sub.id, now)
                await self._subscriptions.set_expiry_disable_handled_at(sub.id, now)
        elif expected_action != "verify":
            raise ValueError("Paid projection was not confirmed after repair")
        if sub.panel_restore_due_at is not None:
            await self._subscriptions.clear_panel_restore_due(sub.id, sub.panel_restore_due_at)
        return after
