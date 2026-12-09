from loguru import logger
from remnapy import RemnawaveSDK

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.exceptions import RetryableTaskError
from app.core.ports import EventPublisher
from app.core.security.permissions import Permission
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.subscriptions.dto import SubscriptionDto
from app.modules.subscriptions.eligibility import get_manageable_subscription, subscription_owner
from app.modules.subscriptions.events import SubscriptionEditedEvent
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.panel import sync_status_after_reset
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.users import UserRepository


class ResetSubscriptionTrafficUseCase(UseCase[int, SubscriptionDto]):
    required_permission = Permission.SUBSCRIPTIONS_TRAFFIC_RESET

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        user_repository: UserRepository,
        remnawave_sdk: RemnawaveSDK,
        event_publisher: EventPublisher,
        uow: UnitOfWork,
        lifecycle_service: SubscriptionLifecycleService,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._user_repository = user_repository
        self._remnawave_sdk = remnawave_sdk
        self._event_publisher = event_publisher
        self._uow = uow
        self._lifecycle_service = lifecycle_service

    async def _execute(self, actor: Actor, data: int) -> SubscriptionDto:
        async with self._uow:
            subscription = await get_manageable_subscription(
                self._subscription_repository, self._user_repository, actor, data
            )

        async with profile_guard(
            self._subscription_repository.session,
            subscription.remnawave_user_id,
            managed=subscription.managed_traffic_cycle or subscription.is_trial,
        ):
            return await self._reset(actor, data)

    async def _reset(self, actor: Actor, data: int) -> SubscriptionDto:
        async with self._uow:
            subscription = await get_manageable_subscription(
                self._subscription_repository, self._user_repository, actor, data
            )
            await self._subscription_repository.assert_no_pending_cycle_renewal(subscription)
            if subscription.managed_traffic_cycle and (
                subscription.grace_until is not None
                or subscription.traffic_cycle_next_at is None
                or subscription.traffic_cycle_next_at <= datetime_now()
                or await self._subscription_repository.has_open_cycle_reset(
                    subscription.remnawave_user_id
                )
            ):
                raise RetryableTaskError("Managed quota reset or grace requires reconciliation")
        panel_user = await self._remnawave_sdk.users.reset_user_traffic(
            subscription.remnawave_user_id
        )
        subscription = await sync_status_after_reset(
            self._lifecycle_service, self._uow, subscription, panel_user
        )

        async with self._uow:
            subscriber = await subscription_owner(self._user_repository, subscription)
            await self._event_publisher.publish(
                SubscriptionEditedEvent(
                    actor=actor,
                    target=subscriber,
                    action="reset_traffic",
                    subscription_id=subscription.id,
                )
            )
        logger.info(f"{actor.log} Reset traffic of subscription '{subscription.id}'")
        return subscription
