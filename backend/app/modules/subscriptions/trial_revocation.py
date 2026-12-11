from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.ports import EventPublisher
from app.modules.subscriptions.credit_segment_repository import CreditSegmentRepository
from app.modules.subscriptions.domain import OWNED_STATUSES
from app.modules.subscriptions.events import SubscriptionEditedEvent
from app.modules.subscriptions.repository import SubscriptionRepository
from app.modules.subscriptions.revoker import PanelSubscriptionRevoker
from app.modules.users import UserDto


class TrialRevocationService:
    def __init__(
        self,
        subscription_repository: SubscriptionRepository,
        credit_segment_repository: CreditSegmentRepository,
        revoker: PanelSubscriptionRevoker,
        event_publisher: EventPublisher,
        uow: UnitOfWork,
    ) -> None:
        self._subscriptions = subscription_repository
        self._segments = credit_segment_repository
        self._revoker = revoker
        self._events = event_publisher
        self._uow = uow

    async def revoke(self, actor: Actor, user: UserDto) -> bool:
        async with self._uow:
            subscriptions = await self._subscriptions.get_live_by_user(user.id)

        changed = False
        for listed in subscriptions:
            if not listed.is_trial:
                continue
            async with self._uow:
                trial = await self._subscriptions.get_by_id_for_update(listed.id)
                # the panel identity may now belong to a paid upgrade
                if (
                    trial.user_id != user.id
                    or not trial.is_trial
                    or trial.status not in OWNED_STATUSES
                    or trial.plan_snapshot.price_paid != 0
                    or trial.replaced_paid
                    or trial.addon_entitlements
                ):
                    continue
                if any(segment.paid > 0 for segment in await self._segments.list_for(trial.id)):
                    continue
                # Keep the row locked until access is gone; an upgrade can reuse this identity.
                await self._revoker.revoke(trial)
                await self._subscriptions.set_paused_by_channel_leave(trial.id, False)
                await self._events.publish(
                    SubscriptionEditedEvent(
                        actor=actor, target=user, action="delete", subscription_id=trial.id
                    )
                )
                changed = True
        return changed
