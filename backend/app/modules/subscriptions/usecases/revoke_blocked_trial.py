from app.core.actor import Actor
from app.core.db.uow import UnitOfWork
from app.core.usecase import UseCase
from app.modules.settings import SettingsRepository
from app.modules.subscriptions.trial_revocation import TrialRevocationService
from app.modules.users import UserRepository


class RevokeBlockedTrialUseCase(UseCase[int, None]):
    required_permission = None

    def __init__(
        self,
        settings_repository: SettingsRepository,
        user_repository: UserRepository,
        trial_revocation: TrialRevocationService,
        uow: UnitOfWork,
    ) -> None:
        self._settings = settings_repository
        self._users = user_repository
        self._trial_revocation = trial_revocation
        self._uow = uow

    async def _execute(self, actor: Actor, data: int) -> None:
        async with self._uow:
            if not (await self._settings.get_bot_requirements()).revoke_trial_on_bot_block:
                return
            user = await self._users.find_by_telegram_id(data)
        if user is not None:
            await self._trial_revocation.revoke(actor, user)
