from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Final, Optional

from remnapy import RemnawaveSDK

from app.core.actor import Actor
from app.core.config import AppConfig
from app.core.db.uow import UnitOfWork
from app.core.enums import PurchaseType, SubscriptionStatus
from app.core.error_codes import ErrorCode
from app.core.exceptions import PermissionDeniedError, RetryableTaskError, ValidationError
from app.core.ports import EventPublisher
from app.core.security.permissions import Permission
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.pricing import PricingRepository
from app.modules.settings import SettingsRepository
from app.modules.subscriptions.change_credit import ChangeCreditCalculator
from app.modules.subscriptions.dto import PurchaseSubscriptionDto, SubscriptionDto
from app.modules.subscriptions.eligibility import PurchaseEligibility, get_owned_target
from app.modules.subscriptions.idempotency_repository import PurchaseIdempotencyRepository
from app.modules.subscriptions.lifecycle import SubscriptionLifecycleService
from app.modules.subscriptions.ports import RecurringPaymentCloser
from app.modules.subscriptions.profile_guard import profile_guard
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.usecases.purchase_subscription.change import ChangePurchase
from app.modules.subscriptions.usecases.purchase_subscription.new import NewPurchase
from app.modules.subscriptions.usecases.purchase_subscription.renew import RenewPurchase
from app.modules.users import UserRepository

STALE_CLAIM_AFTER: Final[timedelta] = timedelta(minutes=15)


class PurchaseSubscriptionUseCase(UseCase[PurchaseSubscriptionDto, SubscriptionDto]):
    required_permission = Permission.PUBLIC

    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        eligibility: PurchaseEligibility,
        remnawave_sdk: RemnawaveSDK,
        uow: UnitOfWork,
        event_publisher: EventPublisher,
        lifecycle_service: SubscriptionLifecycleService,
        pricing_repository: PricingRepository,
        idempotency_repository: PurchaseIdempotencyRepository,
        user_repository: UserRepository,
        config: AppConfig,
        settings_repository: SettingsRepository,
        recurring_closer: RecurringPaymentCloser,
    ) -> None:
        self._subscription_repository = subscription_repository
        self._idempotency = idempotency_repository
        self._eligibility = eligibility
        self._uow = uow
        # one step per purchase type, sharing this usecase's dependencies
        self._new = NewPurchase(
            subscription_repository,
            idempotency_repository,
            eligibility,
            remnawave_sdk,
            uow,
            event_publisher,
            user_repository,
            config,
            lifecycle_service,
        )
        self._renew = RenewPurchase(
            subscription_repository,
            idempotency_repository,
            remnawave_sdk,
            uow,
            event_publisher,
            lifecycle_service,
            settings_repository,
        )
        self._change = ChangePurchase(
            subscription_repository,
            idempotency_repository,
            remnawave_sdk,
            uow,
            event_publisher,
            recurring_closer,
            ChangeCreditCalculator(
                remnawave_sdk, uow, pricing_repository, settings_repository, lifecycle_service
            ),
            lifecycle_service,
            settings_repository,
        )

    async def _assert_squads_in_panel(self, data: PurchaseSubscriptionDto) -> None:
        # a renewal sends only the new expiry, the rest write the plan's squads
        if data.purchase_type is not PurchaseType.RENEW:
            await self._eligibility.assert_squads_in_panel(
                data.plan_snapshot.internal_squads, data.plan_snapshot.external_squad
            )

    async def _execute(self, actor: Actor, data: PurchaseSubscriptionDto) -> SubscriptionDto:
        if data.user_id != actor.id and not actor.is_privileged:
            raise PermissionDeniedError
        await self._assert_squads_in_panel(data)

        if data.idempotency_key is not None:
            token, existing = await self._claim_or_return_existing(
                data.idempotency_key, data.purchase_type
            )
            if existing is not None:
                return existing
            data = replace(data, claim_token=token)

        # a released key lets a retry start over; release keeps a RENEW's key once
        # its expire_at is pinned, so the retry re-applies that value
        try:
            if data.purchase_type is PurchaseType.NEW:
                return await self._new.run(actor, data)
            return await self._guarded_target_purchase(actor, data)
        except BaseException:
            await self._release_idempotency_key_best_effort(data.idempotency_key, data.claim_token)
            raise

    async def _guarded_target_purchase(
        self, actor: Actor, data: PurchaseSubscriptionDto
    ) -> SubscriptionDto:
        if data.target_subscription_id is None:
            return await self._target_purchase(actor, data)
        async with self._uow:
            target = await get_owned_target(
                self._subscription_repository, data.target_subscription_id, data.user_id
            )
            live = await self._subscription_repository.find_by_remnawave_user_id(
                target.remnawave_user_id
            )
            managed = target.managed_traffic_cycle or (
                live is not None and live.managed_traffic_cycle
            )
        async with profile_guard(
            self._subscription_repository.session,
            target.remnawave_user_id,
            managed=managed or data.plan_snapshot.traffic_reset_by_core,
        ):
            if managed:
                async with self._uow:
                    live = await self._subscription_repository.find_by_remnawave_user_id(
                        target.remnawave_user_id
                    )
                    if data.idempotency_key is not None:
                        existing_id = await self._idempotency.check_claim(
                            data.idempotency_key, data.claim_token
                        )
                        if existing_id is not None:
                            return await self._subscription_repository.get_by_id(existing_id)
                    if live is not None and live.status is not SubscriptionStatus.DELETED:
                        await self._assert_managed_purchase_ready(live, data)
                data = replace(data, exact_days=True, reset_traffic=False)
            return await self._target_purchase(actor, data)

    async def _assert_managed_purchase_ready(
        self, subscription: SubscriptionDto, data: PurchaseSubscriptionDto
    ) -> None:
        await self._subscription_repository.assert_no_pending_cycle_renewal(
            subscription, except_key=data.idempotency_key
        )
        if (
            data.purchase_type is PurchaseType.CHANGE
            or (data.price_paid > 0 and subscription.expire_at <= datetime_now())
        ) and await self._subscription_repository.has_open_cycle_reset(
            subscription.remnawave_user_id
        ):
            raise RetryableTaskError("Previous quota reset requires reconciliation")

    async def _target_purchase(
        self, actor: Actor, data: PurchaseSubscriptionDto
    ) -> SubscriptionDto:
        if data.purchase_type is PurchaseType.RENEW:
            return await self._renew.run(actor, data)
        if data.purchase_type is PurchaseType.CHANGE:
            return await self._change.run(actor, data)
        raise NotImplementedError(f"purchase_type '{data.purchase_type}' not yet implemented")

    async def _claim_or_return_existing(
        self, key: str, purchase_type: PurchaseType
    ) -> tuple[Optional[datetime], Optional[SubscriptionDto]]:
        async with self._uow:
            token = await self._idempotency.claim(key, stale_after=STALE_CLAIM_AFTER)
        async with self._uow:
            if token is not None:
                return token, None
            existing_id = await self._idempotency.find_subscription_id(key)
            if existing_id is not None:
                return None, await self._subscription_repository.get_by_id(existing_id)
            if (
                purchase_type is PurchaseType.RENEW
                and await self._idempotency.find_pending_renew_expire_at(key) is not None
            ):
                # resume: the renewal re-applies the pinned expire_at
                return await self._idempotency.find_claim_token(key), None
            raise ValidationError(
                f"Purchase with idempotency_key '{key}' is already in progress",
                code=ErrorCode.PURCHASE_IN_PROGRESS,
            )

    async def _release_idempotency_key_best_effort(
        self, key: Optional[str], token: Optional[datetime]
    ) -> None:
        if key is None or token is None:
            return
        with suppress(Exception):
            async with self._uow:
                await self._idempotency.release(key, token)
