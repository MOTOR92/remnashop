from contextlib import suppress
from typing import Optional

from loguru import logger
from remnapy import RemnawaveSDK
from remnapy.models import UpdateUserRequestDto

from app.core.actor import Actor
from app.core.constants import GB_TO_BYTES
from app.core.db.uow import UnitOfWork
from app.core.enums import AddOnType, SubscriptionStatus
from app.core.error_codes import ErrorCode
from app.core.events import changed_fields
from app.core.exceptions import ValidationError
from app.core.ports import EventPublisher
from app.core.security.permissions import Permission, PermissionPolicy
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.settings import GraceSettingsDto, SettingsRepository
from app.modules.subscriptions.dto import SubscriptionDto, UpdateSubscriptionDto
from app.modules.subscriptions.eligibility import (
    get_manageable_subscription,
    lock_live_subscription,
    subscription_owner,
)
from app.modules.subscriptions.events import SubscriptionEditedEvent
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.panel import panel_update, restore
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.users import UserRepository


def _effective(base: int, subscription: SubscriptionDto, addon_type: AddOnType) -> int:
    # 0 = unlimited; an add-on on top must not turn it into a finite cap
    bonus = sum(e.amount for e in subscription.addon_entitlements if e.type is addon_type)
    return base and base + bonus


def _check_edit(actor: Actor, data: UpdateSubscriptionDto) -> None:
    if data.squads is not None:
        PermissionPolicy.require(actor, Permission.SUBSCRIPTIONS_SQUADS_MANAGE)
    # the panel refuses a past expireAt on update
    if data.expire_at is not None and data.expire_at <= datetime_now():
        raise ValidationError(
            "The expiry date must be in the future",
            code=ErrorCode.SUBSCRIPTION_EXPIRE_AT_IN_PAST,
        )


def _check_quota_edit(old: SubscriptionDto, data: UpdateSubscriptionDto) -> None:
    if old.managed_traffic_cycle and data.traffic_limit == 0:
        raise ValidationError(
            "Cannot turn a managed quota into unlimited traffic",
            code=ErrorCode.PLAN_NOT_AVAILABLE,
        )
    if old.managed_traffic_cycle and (
        data.traffic_limit_strategy is not None
        and data.traffic_limit_strategy != old.traffic_limit_strategy
    ):
        raise ValidationError(
            "Cannot edit a managed quota cadence", code=ErrorCode.PLAN_NOT_AVAILABLE
        )


def _panel_request(
    old: SubscriptionDto,
    data: UpdateSubscriptionDto,
    grace: Optional[GraceSettingsDto],
    *,
    exits_grace: bool,
) -> Optional[UpdateUserRequestDto]:
    """What the edit pushes to the panel; None while grace keeps the panel on
    its own config or the edit changes nothing the panel holds."""
    # None reaches the panel as null, which empties its tag
    tag_change = {"tag": data.tag} if data.tag is not None or "tag" in data.cleared else {}
    # left out when empty, the panel keeps its own
    squads_change = (
        {
            "active_internal_squads": data.squads.internal_squads or None,
            "external_squad_uuid": data.squads.external_squad,
        }
        if data.squads is not None
        else {}
    )
    limits = (data.traffic_limit, data.device_limit, data.traffic_limit_strategy, data.expire_at)
    if (old.grace_until is not None and not exits_grace) or not (
        tag_change or squads_change or any(value is not None for value in limits)
    ):
        return None

    traffic_limit = old.traffic_limit if data.traffic_limit is None else data.traffic_limit
    device_limit = old.device_limit if data.device_limit is None else data.device_limit
    request = panel_update(
        id=old.remnawave_user_id,
        traffic_limit_bytes=_effective(traffic_limit, old, AddOnType.TRAFFIC) * GB_TO_BYTES,
        hwid_device_limit=_effective(device_limit, old, AddOnType.DEVICES),
        traffic_limit_strategy=(
            old.panel_traffic_limit_strategy
            if old.managed_traffic_cycle
            else data.traffic_limit_strategy
        ),
        expire_at=data.expire_at,
        **tag_change,
        **squads_change,
    )
    if exits_grace:
        # the panel holds the grace config: the row's own goes back with the edit
        request = restore(old, left_grace=grace).model_copy(
            update=request.model_dump(exclude_unset=True)
        )
    return request


class UpdateSubscriptionUseCase(UseCase[UpdateSubscriptionDto, SubscriptionDto]):
    required_permission = Permission.SUBSCRIPTIONS_UPDATE

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        user_repository: UserRepository,
        remnawave_sdk: RemnawaveSDK,
        event_publisher: EventPublisher,
        uow: UnitOfWork,
        lifecycle_service: SubscriptionLifecycleService,
        settings_repository: SettingsRepository,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._user_repository = user_repository
        self._remnawave_sdk = remnawave_sdk
        self._event_publisher = event_publisher
        self._uow = uow
        self._lifecycle_service = lifecycle_service
        self._settings_repository = settings_repository

    async def _execute(self, actor: Actor, data: UpdateSubscriptionDto) -> SubscriptionDto:
        _check_edit(actor, data)
        async with self._uow:
            old = await get_manageable_subscription(
                self._subscription_repository, self._user_repository, actor, data.subscription_id
            )
        async with profile_guard(
            self._subscription_repository.session,
            old.remnawave_user_id,
            managed=old.managed_traffic_cycle or old.is_trial,
        ):
            return await self._update(actor, data)

    async def _update(self, actor: Actor, data: UpdateSubscriptionDto) -> SubscriptionDto:
        async with self._uow:
            old = await get_manageable_subscription(
                self._subscription_repository, self._user_repository, actor, data.subscription_id
            )
            _check_quota_edit(old, data)
            await self._subscription_repository.assert_no_pending_cycle_renewal(old)
            grace: Optional[GraceSettingsDto] = None
            if old.grace_until is not None:
                grace = await self._settings_repository.get_grace_settings()
        # a new expiry ends grace; anything else waits in the row for its end
        exits_grace = old.grace_until is not None and data.expire_at is not None
        request = _panel_request(old, data, grace, exits_grace=exits_grace)
        panel_status: Optional[SubscriptionStatus] = None
        if request is not None:
            panel_user = await self._remnawave_sdk.users.update_user(request)
            panel_status = SubscriptionStatus(panel_user.status)

        try:
            async with self._uow:
                locked = await lock_live_subscription(
                    self._subscription_repository, data.subscription_id
                )
                subscription = await self._subscription_repository.update(data)
                if not exits_grace and (old.grace_until is None) != (locked.grace_until is None):
                    # grace started or ended while the edit ran: the panel holds the wrong
                    # config, the edit's over grace's or the previous one over the edit's
                    await self._subscription_repository.mark_panel_restore_due(
                        subscription.id, datetime_now()
                    )
                if exits_grace:
                    subscription = await self._subscription_repository.set_grace_until(
                        subscription.id, None
                    )
                if data.expire_at is not None:
                    # a hand-set end: the next calendar term counts from its day
                    subscription = await self._subscription_repository.set_term_anchor_day(
                        subscription.id, None
                    )
                if panel_status is not None:
                    subscription = await self._lifecycle_service.sync_status(
                        subscription.id, panel_status
                    )
                await self._publish(actor, old, subscription, data)
        except Exception:
            if request is not None:
                with suppress(Exception):
                    owner = await self._panel_owner(old)
                    rollback = restore(owner, grace=grace)
                    if data.squads is not None and rollback.active_internal_squads is None:
                        # an empty list too: left out, the edit's squads would stay
                        rollback = rollback.model_copy(update={"active_internal_squads": []})
                    await self._remnawave_sdk.users.update_user(rollback)
            raise

        logger.info(f"{actor.log} Updated subscription '{subscription.id}'")
        return subscription

    async def _publish(
        self,
        actor: Actor,
        old: SubscriptionDto,
        subscription: SubscriptionDto,
        data: UpdateSubscriptionDto,
    ) -> None:
        subscriber = await subscription_owner(self._user_repository, subscription)
        edited_fields = changed_fields(
            old, subscription, set(vars(data)) - {"subscription_id", "cleared", "squads"}
        )
        if edited_fields:
            await self._event_publisher.publish(
                SubscriptionEditedEvent(
                    actor=actor,
                    target=subscriber,
                    action="update",
                    subscription_id=subscription.id,
                    changed_fields=edited_fields,
                )
            )
        if data.squads is not None:
            await self._event_publisher.publish(
                SubscriptionEditedEvent(
                    actor=actor, target=subscriber, action="squads", subscription_id=subscription.id
                )
            )

    async def _panel_owner(self, old: SubscriptionDto) -> SubscriptionDto:
        # a plan change keeps the panel user for its new row; that row's limits win
        async with self._uow:
            owner = await self._subscription_repository.find_by_remnawave_user_id_for_update(
                old.remnawave_user_id
            )
        return owner or old
