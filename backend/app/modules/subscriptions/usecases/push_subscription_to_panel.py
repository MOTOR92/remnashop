from typing import Final, Optional
from uuid import UUID

from loguru import logger
from remnapy import RemnawaveSDK
from remnapy.enums import ErrorCode as RemnawaveErrorCode
from remnapy.exceptions import NotFoundError as RemnawaveNotFoundError

from app.core.actor import Actor
from app.core.config import AppConfig
from app.core.db.uow import UnitOfWork
from app.core.events import changed_fields
from app.core.ports import EventPublisher
from app.core.security.permissions import Permission
from app.core.usecase import UseCase
from app.modules.settings import SettingsRepository
from app.modules.subscriptions.dto import (
    PushSubscriptionToPanelDto,
    SubscriptionDto,
    UpdateSubscriptionSquadsDto,
)
from app.modules.subscriptions.eligibility import get_manageable_subscription, subscription_owner
from app.modules.subscriptions.events import SubscriptionEditedEvent
from app.modules.subscriptions.panel_squads import replace_squads
from app.modules.subscriptions.panel_sync import push_to_panel, recreate_in_panel
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.users import UserDto, UserRepository

_SQUAD_FIELDS: Final[tuple[str, ...]] = ("internal_squads", "external_squad")


class PushSubscriptionToPanelUseCase(UseCase[PushSubscriptionToPanelDto, SubscriptionDto]):
    """Puts one subscription's configuration and on/off switch into the panel;
    a subscription whose panel user is gone gets a new one. Squads the panel
    no longer has are replaced first, as the admin picked."""

    required_permission = Permission.SUBSCRIPTIONS_PUSH_TO_PANEL

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        user_repository: UserRepository,
        remnawave_sdk: RemnawaveSDK,
        event_publisher: EventPublisher,
        uow: UnitOfWork,
        config: AppConfig,
        settings_repository: SettingsRepository,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._user_repository = user_repository
        self._remnawave_sdk = remnawave_sdk
        self._event_publisher = event_publisher
        self._uow = uow
        self._prefix = config.remnawave.username_prefix
        self._settings_repository = settings_repository

    async def _execute(self, actor: Actor, data: PushSubscriptionToPanelDto) -> SubscriptionDto:
        async with self._uow:
            subscription = await get_manageable_subscription(
                self._subscription_repository, self._user_repository, actor, data.subscription_id
            )
        async with profile_guard(
            self._subscription_repository.session,
            subscription.remnawave_user_id,
            managed=subscription.managed_traffic_cycle or subscription.is_trial,
        ):
            return await self._push(actor, data)

    async def _push(self, actor: Actor, data: PushSubscriptionToPanelDto) -> SubscriptionDto:
        async with self._uow:
            subscription = await get_manageable_subscription(
                self._subscription_repository, self._user_repository, actor, data.subscription_id
            )
            await self._subscription_repository.assert_no_pending_cycle_renewal(subscription)
            owner = await subscription_owner(self._user_repository, subscription)
            subscription = await self._replace_squads(
                actor, owner, subscription, data.squad_replacements
            )
            grace = await self._settings_repository.get_grace_settings()
        try:
            await push_to_panel(self._remnawave_sdk, subscription, owner, grace)
        except RemnawaveNotFoundError as error:
            # a missing squad or a proxy's bare 404 isn't a missing user: recreating then
            # would leave the old panel user working with no row behind it
            if error.code != RemnawaveErrorCode.USER_NOT_FOUND:
                raise
            subscription = await recreate_in_panel(
                self._remnawave_sdk,
                self._subscription_repository,
                self._user_repository,
                self._uow,
                subscription,
                self._prefix,
            )

        async with self._uow:
            await self._event_publisher.publish(
                SubscriptionEditedEvent(
                    actor=actor,
                    target=owner,
                    action="push_to_panel",
                    subscription_id=subscription.id,
                )
            )
        logger.info(f"{actor.log} Pushed subscription '{subscription.id}' to the panel")
        return subscription

    async def _replace_squads(
        self,
        actor: Actor,
        owner: UserDto,
        subscription: SubscriptionDto,
        replacements: dict[UUID, Optional[UUID]],
    ) -> SubscriptionDto:
        internal, external = replace_squads(
            subscription.internal_squads, subscription.external_squad, replacements
        )
        if (internal, external) == (subscription.internal_squads, subscription.external_squad):
            return subscription
        updated = await self._subscription_repository.update_squads(
            UpdateSubscriptionSquadsDto(
                subscription_id=subscription.id, internal_squads=internal, external_squad=external
            )
        )
        await self._event_publisher.publish(
            SubscriptionEditedEvent(
                actor=actor,
                target=owner,
                action="squads",
                subscription_id=subscription.id,
                changed_fields=changed_fields(subscription, updated, _SQUAD_FIELDS),
            )
        )
        return updated
