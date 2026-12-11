import dataclasses
import json
from typing import Final

from redis.asyncio import Redis

from app.core.actor import Actor
from app.core.constants import REDIS_KEY_PREFIX
from app.core.db.uow import UnitOfWork
from app.core.events import EVENT_ROW_FIELDS, SystemEvent
from app.core.ports import EventPublisher
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.cabinet_auth import keep_surge_captcha_on
from app.modules.event_log import EventOutboxRepository
from app.modules.notifications import DeliverNotificationDto, DeliverNotificationUseCase
from app.modules.overview.dto import AttentionKind
from app.modules.overview.events import SystemHealthDegradedEvent, SystemHealthRestoredEvent
from app.modules.overview.system_health import (
    SURGE_KINDS,
    HealthState,
    advance,
    drop_worker_consequences,
    read_health_problems,
    read_service_problems,
    read_surge_problems,
)
from app.modules.subscriptions import SubscriptionStatsRepository
from app.modules.transactions import TransactionStatsRepository
from app.modules.users import UserStatsRepository

_STATE_KEY: Final[str] = f"{REDIS_KEY_PREFIX}system_health:state"


class CheckSystemHealthUseCase(UseCase[None, None]):
    required_permission = None

    def __init__(
        self,
        redis: Redis,
        uow: UnitOfWork,
        event_publisher: EventPublisher,
        deliver_notification_use_case: DeliverNotificationUseCase,
        outbox_repository: EventOutboxRepository,
        transaction_stats: TransactionStatsRepository,
        user_stats: UserStatsRepository,
        subscription_stats: SubscriptionStatsRepository,
    ) -> None:
        self._redis = redis
        self._uow = uow
        self._event_publisher = event_publisher
        self._deliver_notification_use_case = deliver_notification_use_case
        self._outbox_repository = outbox_repository
        self._transaction_stats = transaction_stats
        self._user_stats = user_stats
        self._subscription_stats = subscription_stats

    async def _execute(self, actor: Actor, data: None) -> None:
        raw = await self._redis.get(_STATE_KEY)
        state = HealthState(**json.loads(raw)) if raw else HealthState(streaks={}, alerted={})
        problems = await read_health_problems(self._redis)
        now = datetime_now()
        async with self._uow:
            problems += await read_service_problems(
                self._redis, self._outbox_repository, self._transaction_stats, now
            )
            problems += await read_surge_problems(self._user_stats, self._subscription_stats, now)
        if any(p.kind in SURGE_KINDS for p in problems):
            await keep_surge_captcha_on(self._redis)
        transition = advance(state, drop_worker_consequences(state, problems))
        events: list[SystemEvent] = [
            SystemHealthDegradedEvent(kind=p.kind, subject=p.subject or "", value=p.value or 0)
            for p in transition.degraded
        ]
        for key in transition.restored:
            kind, _, subject = key.partition(":")
            # a kind dropped by a release while its alert was active
            if kind in AttentionKind:
                events.append(SystemHealthRestoredEvent(kind=AttentionKind(kind), subject=subject))
        for event in events:
            await self._deliver(event)
        async with self._uow:
            for event in events:
                await self._event_publisher.publish(event)
        await self._redis.set(_STATE_KEY, json.dumps(dataclasses.asdict(transition.state)))

    async def _deliver(self, event: SystemEvent) -> None:
        # sent from here, not by the worker's outbox subscriber: a stopped worker
        # is one of the things being reported
        payload = {k: v for k, v in dataclasses.asdict(event).items() if k not in EVENT_ROW_FIELDS}
        await self._deliver_notification_use_case.system(
            DeliverNotificationDto(
                event_type=event.event_type, payload=payload, actor_id=None, ip_address=None
            )
        )
