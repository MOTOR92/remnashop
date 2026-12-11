from typing import Optional

from loguru import logger
from remnapy import RemnawaveSDK

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.enums import SubscriptionStatus
from app.core.ports import EventPublisher
from app.core.usecase import UseCase
from app.modules.settings import SettingsRepository
from app.modules.subscriptions.dto import (
    ChannelMembershipAction,
    ChannelMembershipDto,
    ChannelMembershipResultDto,
    SubscriptionDto,
)
from app.modules.subscriptions.events import SubscriptionEditedEvent
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.panel import drop_connections
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.trial_revocation import TrialRevocationService
from app.modules.users import UserRepository


def _affected(subscription: SubscriptionDto, joined: bool) -> bool:
    if not subscription.is_trial:
        return False
    if joined:
        # an admin's own disable stays: only what a channel leave paused comes back
        return (
            subscription.status is SubscriptionStatus.DISABLED
            and subscription.paused_by_channel_leave
        )
    return subscription.status is SubscriptionStatus.ACTIVE


class ApplyChannelMembershipUseCase(
    UseCase[ChannelMembershipDto, Optional[ChannelMembershipResultDto]]
):
    """Pauses a customer's trials when they leave the required channel and
    resumes them on return, or revokes them for good when the shop says so.
    Returns the customer and what happened when anything changed."""

    required_permission = None

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        user_repository: UserRepository,
        settings_repository: SettingsRepository,
        remnawave_sdk: RemnawaveSDK,
        lifecycle_service: SubscriptionLifecycleService,
        event_publisher: EventPublisher,
        uow: UnitOfWork,
        trial_revocation: TrialRevocationService,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._user_repository = user_repository
        self._settings_repository = settings_repository
        self._remnawave_sdk = remnawave_sdk
        self._lifecycle_service = lifecycle_service
        self._event_publisher = event_publisher
        self._uow = uow
        self._trial_revocation = trial_revocation

    async def _execute(
        self, actor: Actor, data: ChannelMembershipDto
    ) -> Optional[ChannelMembershipResultDto]:
        async with self._uow:
            requirements = await self._settings_repository.get_bot_requirements()
            if not (
                requirements.trial_channel_guard
                and requirements.channel_required
                and requirements.channel_id == data.chat_id
            ):
                return None
            user = await self._user_repository.find_by_telegram_id(data.telegram_id)
            if user is None:
                return None
            revoke = requirements.revoke_trial_on_channel_leave and not data.joined
            owned = (
                [] if revoke else await self._subscription_repository.get_active_by_user(user.id)
            )

        if revoke:
            if await self._trial_revocation.revoke(actor, user):
                return ChannelMembershipResultDto(user=user, action=ChannelMembershipAction.REVOKED)
            return None

        targets = [s for s in owned if _affected(s, data.joined)]
        users = self._remnawave_sdk.users
        changed = 0
        for listed in targets:
            async with self._uow:
                subscription = await self._subscription_repository.get_by_id_for_update(listed.id)
                if subscription.user_id != user.id or not _affected(subscription, data.joined):
                    continue
                # A revocation or paid upgrade must not race the panel toggle.
                if data.joined:
                    panel_status = (await users.enable_user(subscription.remnawave_user_id)).status
                else:
                    panel_status = (await users.disable_user(subscription.remnawave_user_id)).status
                    await drop_connections(self._remnawave_sdk, subscription.remnawave_user_id)
                await self._lifecycle_service.sync_status(
                    subscription.id, SubscriptionStatus(panel_status)
                )
                await self._subscription_repository.set_paused_by_channel_leave(
                    subscription.id, not data.joined
                )
                await self._event_publisher.publish(
                    SubscriptionEditedEvent(
                        actor=actor,
                        target=user,
                        action="enable" if data.joined else "disable",
                        subscription_id=subscription.id,
                    )
                )
                changed += 1

        if not changed:
            return None
        verb = "Resumed" if data.joined else "Paused"
        logger.info(f"{actor.log} {verb} {changed} trial(s) of {user.log} on channel membership")
        action = ChannelMembershipAction.RESUMED if data.joined else ChannelMembershipAction.PAUSED
        return ChannelMembershipResultDto(user=user, action=action)
