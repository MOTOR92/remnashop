from typing import Optional

from loguru import logger
from remnapy import RemnawaveSDK
from remnapy.models import UpdateUserRequestDto

from app.core.actor import Actor
from app.core.constants import GB_TO_BYTES
from app.core.db.uow import UnitOfWork
from app.core.enums import AddOnType, SubscriptionStatus
from app.core.ports import EventPublisher
from app.core.usecase import UseCase
from app.modules.plans import AddOnRepository
from app.modules.subscriptions.dto import GrantAddOnDto, SubscriptionDto
from app.modules.subscriptions.events import SubscriptionAddOnGrantedEvent
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.users import UserRepository


class GrantAddOnUseCase(UseCase[GrantAddOnDto, SubscriptionDto]):
    # system-only: grant_addon_task runs it for a promocode's TRAFFIC/DEVICES
    # reward
    required_permission = None

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        addon_repository: AddOnRepository,
        user_repository: UserRepository,
        remnawave_sdk: RemnawaveSDK,
        uow: UnitOfWork,
        event_publisher: EventPublisher,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._addon_repository = addon_repository
        self._user_repository = user_repository
        self._remnawave_sdk = remnawave_sdk
        self._uow = uow
        self._event_publisher = event_publisher

    async def _execute(self, actor: Actor, data: GrantAddOnDto) -> SubscriptionDto:
        async with self._uow:
            target = await self._subscription_repository.get_by_id(data.subscription_id)
            live = await self._subscription_repository.find_by_remnawave_user_id(
                target.remnawave_user_id
            )
        async with profile_guard(
            self._subscription_repository.session,
            target.remnawave_user_id,
            managed=target.managed_traffic_cycle
            or target.is_trial
            or (live is not None and live.managed_traffic_cycle),
        ):
            return await self._grant(actor, data)

    async def _grant(self, actor: Actor, data: GrantAddOnDto) -> SubscriptionDto:
        async with self._uow:
            addon = await self._addon_repository.get_by_id(data.addon_id)
            target = await self._lock_live_target(data.subscription_id)
            if target is None:
                logger.warning(
                    f"Addon '{addon.id}' not granted: subscription '{data.subscription_id}' "
                    f"and its panel user are gone"
                )
                return await self._subscription_repository.get_by_id(data.subscription_id)

            await self._subscription_repository.assert_no_pending_cycle_renewal(target)
            # a redelivered task: the grant and its event are in already
            repeat = data.idempotency_key is not None and (
                await self._subscription_repository.addon_grant_exists(data.idempotency_key)
            )
            subscription = await self._subscription_repository.grant_entitlement(
                subscription_id=target.id,
                addon_id=addon.id,
                addon_type=addon.type,
                amount=addon.amount,
                idempotency_key=data.idempotency_key,
            )
            # pushed under the row lock: a plan change locks this row before it
            # commits, so it sees the grant and configures the panel after it
            if addon.type == AddOnType.TRAFFIC:
                request = UpdateUserRequestDto(
                    id=subscription.remnawave_user_id,
                    traffic_limit_bytes=subscription.effective_traffic_limit * GB_TO_BYTES,
                )
            else:
                request = UpdateUserRequestDto(
                    id=subscription.remnawave_user_id,
                    hwid_device_limit=subscription.effective_device_limit,
                )
            # grace runs on its own traffic cap, the grace end pushes the add-on;
            # devices are the row's in grace too
            if addon.type != AddOnType.TRAFFIC or subscription.grace_until is None:
                await self._remnawave_sdk.users.update_user(request)
            if not repeat:
                owner = await self._user_repository.find_by_id(subscription.user_id)
                if owner is not None:
                    await self._event_publisher.publish(
                        SubscriptionAddOnGrantedEvent(
                            actor=actor,
                            target=owner,
                            subscription_id=subscription.id,
                            addon_id=addon.id,
                            addon_type=addon.type,
                            amount=addon.amount,
                        )
                    )

        logger.info(
            f"Granted addon '{addon.id}' ({addon.amount} {addon.type.value}) "
            f"to subscription '{subscription.id}'"
        )
        return subscription

    async def _lock_live_target(self, subscription_id: int) -> Optional[SubscriptionDto]:
        target = await self._subscription_repository.get_by_id_for_update(subscription_id)
        if target.status is not SubscriptionStatus.DELETED:
            return target
        # replaced by a plan change after the promocode was activated: the reward
        # goes to the row that owns the panel user now
        live = await self._subscription_repository.find_by_remnawave_user_id_for_update(
            target.remnawave_user_id
        )
        if live is None or live.status is SubscriptionStatus.DELETED:
            return None
        return live
