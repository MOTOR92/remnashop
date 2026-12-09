from datetime import datetime
from typing import Optional

from loguru import logger
from remnapy import RemnawaveSDK
from remnapy.enums import ErrorCode as RemnawaveErrorCode
from remnapy.enums import UserStatus
from remnapy.exceptions import NotFoundError as RemnawaveNotFoundError
from remnapy.models import UserResponseDto

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.enums import SubscriptionStatus
from app.core.exceptions import RetryableTaskError
from app.core.ports import EventPublisher
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.settings import GraceSettingsDto, SettingsRepository
from app.modules.subscriptions import traffic_grace
from app.modules.subscriptions.dto import SubscriptionDto
from app.modules.subscriptions.eligibility import subscription_owner
from app.modules.subscriptions.events import (
    SubscriptionExpiredEvent,
    SubscriptionTrafficLimitedEvent,
)
from app.modules.subscriptions.panel import drop_connections, restore, revert_panel_to_owner
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.users import UserRepository


class EndGraceUseCase(UseCase[int, None]):
    """Puts the plan's config back into the panel once grace has run out; the
    panel user stays expired, as it expired by itself at the grace end."""

    # system-only: the expiry webhook and the grace sweep
    required_permission = None

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        user_repository: UserRepository,
        settings_repository: SettingsRepository,
        remnawave_sdk: RemnawaveSDK,
        uow: UnitOfWork,
        event_publisher: EventPublisher,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._user_repository = user_repository
        self._settings_repository = settings_repository
        self._remnawave_sdk = remnawave_sdk
        self._uow = uow
        self._event_publisher = event_publisher

    async def _execute(self, actor: Actor, data: int) -> None:
        async with self._uow:
            subscription = await self._subscription_repository.get_by_id(data)
            settings = await self._settings_repository.get_grace_settings()
        if subscription.grace_reason == "LIMITED":
            await self._end_traffic_grace(subscription, settings)
            return
        await self._end_expiry_grace(subscription, settings)

    async def _end_expiry_grace(
        self,
        subscription: SubscriptionDto,
        settings: GraceSettingsDto,
    ) -> None:
        data = subscription.id
        if not _ended(subscription.grace_until) or (
            subscription.status is SubscriptionStatus.DELETED
        ):
            return
        try:
            # the row's own config, its past expiry left out
            await self._remnawave_sdk.users.update_user(restore(subscription, left_grace=settings))
        except RemnawaveNotFoundError as error:
            # a missing squad or a proxy's bare 404 may pass on a retry
            if error.code != RemnawaveErrorCode.USER_NOT_FOUND:
                raise RetryableTaskError(
                    f"Grace end push of subscription '{data}' failed"
                ) from error
            # deleted in the panel, its webhook lost: nothing holds the grace config now
            logger.warning(f"Panel user of subscription '{data}' is gone, ending its grace as is")
        except Exception as error:
            raise RetryableTaskError(f"Grace end push of subscription '{data}' failed") from error

        async with self._uow:
            current = await self._subscription_repository.get_by_id_for_update(data)
            replaced = current.status is SubscriptionStatus.DELETED
            # a renewal or an admin's extension cleared it meanwhile: the push above went
            # out from the row before it and may have landed over theirs
            stale = not replaced and not _ended(current.grace_until)
            if not replaced and not stale:
                await self._subscription_repository.end_grace(data)
                # an admin's switch-off during grace: access ends, but it didn't expire
                if current.status is SubscriptionStatus.EXPIRED:
                    owner = await subscription_owner(self._user_repository, current)
                    await self._event_publisher.publish(
                        SubscriptionExpiredEvent(user=owner, subscription_id=data)
                    )
        if replaced:
            # a plan change took the panel user over while the push ran
            await revert_panel_to_owner(
                self._remnawave_sdk, self._subscription_repository, self._uow, current
            )
            return
        if stale:
            # the grace end is recorded either way; the next sync or push sets it right
            try:
                await self._remnawave_sdk.users.update_user(
                    restore(current, grace=settings, left_grace=settings)
                )
            except Exception:
                logger.exception(f"Failed to put subscription '{data}' back after its grace end")
                async with self._uow:
                    # the minute cron pushes it again
                    await self._subscription_repository.mark_panel_restore_due(data, datetime_now())
                return
            logger.info(f"Subscription '{data}' left grace while its end was being pushed")
            return
        logger.info(f"Grace of subscription '{data}' ended")

    async def _end_traffic_grace(
        self, subscription: SubscriptionDto, settings: GraceSettingsDto
    ) -> None:
        if subscription.status is SubscriptionStatus.DELETED:
            return
        assert subscription.grace_until is not None
        async with self._uow:
            owner = await subscription_owner(self._user_repository, subscription)
        try:
            panel = await self._remnawave_sdk.users.get_user_by_id(subscription.remnawave_user_id)
        except Exception as error:
            raise RetryableTaskError("Traffic grace panel lookup failed") from error
        now = datetime_now()
        restored = traffic_grace.paid_quota_restored(subscription, panel, now)
        used = traffic_grace.observed_usage(panel)
        exhausted = (
            subscription.grace_started_at is not None
            and used is not None
            and used >= (subscription.limited_grace_limit_bytes or 0)
        )
        if (
            subscription.grace_until > now
            and not restored
            and not exhausted
            and not traffic_grace.quota_reset_observed(subscription, panel, now)
        ):
            return
        status = await self._restore_paid(subscription, panel, settings, restored, owner.is_blocked)
        await drop_connections(self._remnawave_sdk, subscription.remnawave_user_id)
        async with self._uow:
            current = await self._subscription_repository.get_by_id_for_update(subscription.id)
            # Ignore bookkeeping fields such as grace_attempted_at. The commercial
            # row may have been renewed, edited, disabled or replaced during the push.
            if _same_claim(subscription, current):
                await self._subscription_repository.finish_traffic_grace(current.id, status)
                if status is SubscriptionStatus.EXPIRED:
                    await self._event_publisher.publish(
                        SubscriptionExpiredEvent(user=owner, subscription_id=current.id)
                    )
                elif status is SubscriptionStatus.LIMITED:
                    await self._event_publisher.publish(
                        SubscriptionTrafficLimitedEvent(user=owner, subscription_id=current.id)
                    )
                return
            await self._subscription_repository.mark_panel_restore_due(current.id, datetime_now())
        await revert_panel_to_owner(
            self._remnawave_sdk, self._subscription_repository, self._uow, current, settings
        )

    async def _restore_paid(
        self,
        current: SubscriptionDto,
        panel: UserResponseDto,
        settings: GraceSettingsDto,
        restored: bool,
        blocked: bool,
    ) -> SubscriptionStatus:
        expired = current.expire_at <= datetime_now()
        if not (
            traffic_grace.matches_paid(current, panel)
            or traffic_grace.matches_reserve(current, panel)
            or (
                expired
                and panel.expire_at == current.grace_until
                and traffic_grace.matches_paid(current, panel, ignore_expiry=True)
            )
        ):
            raise RetryableTaskError("Traffic grace panel config changed")
        disabled = (
            blocked
            or current.status is SubscriptionStatus.DISABLED
            or panel.status is UserStatus.DISABLED
        )
        status = (
            SubscriptionStatus.DISABLED
            if disabled
            else SubscriptionStatus.EXPIRED
            if expired
            else SubscriptionStatus.ACTIVE
            if restored
            else SubscriptionStatus.LIMITED
        )
        request = restore(current, left_grace=settings)
        if status is SubscriptionStatus.EXPIRED:
            if panel.status is not UserStatus.EXPIRED:
                raise RetryableTaskError("Waiting for the panel to expire the reserve")
        else:
            request = request.model_copy(update={"status": UserStatus(status.value)})
        try:
            result = await self._remnawave_sdk.users.update_user(request)
        except Exception as error:
            raise RetryableTaskError("Traffic grace restore failed") from error
        if not traffic_grace.matches_paid(
            current, result, ignore_expiry=expired
        ) or result.status is not UserStatus(status.value):
            raise RetryableTaskError("Traffic grace paid projection was not confirmed")
        return status


def _same_claim(before: SubscriptionDto, after: SubscriptionDto) -> bool:
    return all(
        getattr(before, field) == getattr(after, field)
        for field in (
            "grace_until",
            "traffic_grace_claimed_at",
            "status",
            "expire_at",
            "traffic_limit",
            "device_limit",
            "addon_entitlements",
            "internal_squads",
            "external_squad",
            "tag",
            "url",
            "traffic_limit_strategy",
        )
    )


def _ended(grace_until: Optional[datetime]) -> bool:
    return grace_until is not None and grace_until <= datetime_now()
