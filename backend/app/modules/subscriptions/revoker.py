from contextlib import suppress

from loguru import logger
from remnapy import RemnawaveSDK
from remnapy.exceptions import NotFoundError as RemnawaveNotFoundError

from app.core.enums import SubscriptionStatus
from app.modules.subscriptions.dto import SubscriptionDto
from app.modules.subscriptions.profile_guard import guard_in_transaction
from app.modules.subscriptions.repository import SubscriptionRepository


class PanelSubscriptionRevoker:
    """Also the SubscriptionRevoker port for users, which sits below this module."""

    def __init__(
        self, subscription_repository: SubscriptionRepository, remnawave_sdk: RemnawaveSDK
    ) -> None:
        self._subscription_repository = subscription_repository
        self._remnawave_sdk = remnawave_sdk

    async def revoke(self, subscription: SubscriptionDto) -> None:
        await guard_in_transaction(
            self._subscription_repository.session,
            subscription.remnawave_user_id,
            managed=subscription.managed_traffic_cycle or subscription.is_trial,
        )
        current = await self._subscription_repository.get_by_id_for_update(subscription.id)
        if current.status is SubscriptionStatus.DELETED:
            return
        if current.remnawave_user_id != subscription.remnawave_user_id or (
            current.user_id != subscription.user_id
        ):
            raise ValueError("Subscription ownership changed before revocation")
        subscription = current
        await self._subscription_repository.assert_no_pending_cycle_renewal(subscription)
        # Panel first: a failed call propagates before anything local claims
        # access is gone. The row stays as history, marked DELETED so reconcile
        # leaves it alone.
        with suppress(RemnawaveNotFoundError):  # already removed in the panel itself
            await self._remnawave_sdk.users.delete_user(subscription.remnawave_user_id)
        await self._subscription_repository.mark_deleted(subscription.id)
        logger.info(
            f"Revoked panel user '{subscription.remnawave_user_id}' "
            f"of user '{subscription.user_id}'"
        )

    async def revoke_all_by_user(self, user_id: int) -> None:
        subscriptions = sorted(
            await self._subscription_repository.get_live_by_user(user_id),
            key=lambda item: item.remnawave_user_id,
        )
        for subscription in subscriptions:
            await guard_in_transaction(
                self._subscription_repository.session,
                subscription.remnawave_user_id,
                managed=subscription.managed_traffic_cycle or subscription.is_trial,
            )
        for subscription in subscriptions:
            await self._subscription_repository.assert_no_pending_cycle_renewal(subscription)
        for subscription in subscriptions:
            await self.revoke(subscription)
