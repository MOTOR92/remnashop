from loguru import logger

from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.ports import EventPublisher
from app.core.security.permissions import Permission
from app.core.usecase import UseCase
from app.modules.plans.constructor import ConstructorSettingsDto, validate_constructor_plans
from app.modules.plans.events import PlanChangedEvent
from app.modules.plans.repository import PlanRepository


class SetConstructorSettingsUseCase(UseCase[ConstructorSettingsDto, ConstructorSettingsDto]):
    required_permission = Permission.PLANS_UPDATE

    def __init__(
        self, plan_repository: PlanRepository, uow: UnitOfWork, event_publisher: EventPublisher
    ) -> None:
        self._plan_repository = plan_repository
        self._uow = uow
        self._event_publisher = event_publisher

    async def _execute(self, actor: Actor, data: ConstructorSettingsDto) -> ConstructorSettingsDto:
        async with self._uow:
            if data.enabled and data.catalog is not None:
                plans = await self._plan_repository.list_by_ids(
                    [variant.plan_id for variant in data.catalog.variants]
                )
                validate_constructor_plans(data.catalog, plans)
            await self._plan_repository.set_constructor_settings(data)
            await self._event_publisher.publish(PlanChangedEvent(actor=actor, action="constructor"))
        logger.info(f"{actor.log} Updated constructor catalog")
        return data
