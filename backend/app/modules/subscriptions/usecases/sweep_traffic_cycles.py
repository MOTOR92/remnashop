from time import monotonic
from typing import Final

from loguru import logger

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.usecase import UseCase
from app.core.utils.time import datetime_now
from app.modules.subscriptions.traffic_cycle_repository import TrafficCycleRepository
from app.modules.subscriptions.usecases.reset_paid_traffic_cycle import ResetPaidTrafficCycleUseCase

_BATCH_SIZE: Final[int] = 100
_RUN_BUDGET_SECONDS: Final[int] = 40


class SweepTrafficCyclesUseCase(UseCase[None, None]):
    required_permission = None

    def __init__(
        self,
        traffic_cycle_repository: TrafficCycleRepository,
        reset_paid_traffic_cycle_use_case: ResetPaidTrafficCycleUseCase,
        uow: UnitOfWork,
    ) -> None:
        self._cycles = traffic_cycle_repository
        self._reset = reset_paid_traffic_cycle_use_case
        self._uow = uow

    async def _execute(self, actor: Actor, data: None) -> None:
        deadline = monotonic() + _RUN_BUDGET_SECONDS
        async with self._uow:
            due = await self._cycles.due_ids(datetime_now(), _BATCH_SIZE)
        for subscription_id in due:
            if monotonic() >= deadline:
                return
            try:
                result = await self._reset.system(subscription_id)
                if result == "review":
                    logger.warning(
                        "Quota reset requires review for subscription '{}'", subscription_id
                    )
            except Exception as error:
                logger.warning(
                    "Quota reset for subscription '{}' deferred: {}",
                    subscription_id,
                    type(error).__name__,
                )
