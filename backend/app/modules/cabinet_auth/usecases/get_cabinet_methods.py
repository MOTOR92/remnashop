from typing import Optional

from redis.asyncio import Redis

from app.core.config import AppConfig
from app.core.db.uow import UnitOfWork
from app.core.enums import OAuthProvider
from app.modules.cabinet_auth.captcha import captcha_required
from app.modules.cabinet_auth.dto import CabinetMethodsDto, CaptchaWidgetDto
from app.modules.settings import SettingsRepository, bot_username


class GetCabinetMethodsUseCase:
    def __init__(
        self,
        settings_repository: SettingsRepository,
        config: AppConfig,
        uow: UnitOfWork,
        redis: Redis,
    ) -> None:
        self._settings_repository = settings_repository
        self._config = config
        self._uow = uow
        self._redis = redis

    async def execute(self) -> CabinetMethodsDto:
        async with self._uow:
            cabinet = await self._settings_repository.get_cabinet_auth_settings()
            bot = await self._settings_repository.get_bot_settings()
            oauth = await self._settings_repository.get_oauth_settings()
            email = await self._settings_repository.get_email_settings()
        telegram = cabinet.telegram_enabled and bot.is_configured
        deeplink = cabinet.telegram_deeplink_enabled and bot.is_configured
        email_sign_in = cabinet.email_enabled and email.is_configured
        providers: list[OAuthProvider] = []
        # authorize needs the cabinet URL for its redirect
        has_cabinet_url = bool(self._config.cabinet.url)
        if has_cabinet_url and cabinet.telegram_oauth_enabled and oauth.is_telegram_configured:
            providers.append(OAuthProvider.TELEGRAM)
        if has_cabinet_url and cabinet.google_enabled and oauth.is_google_configured:
            providers.append(OAuthProvider.GOOGLE)
        if has_cabinet_url and cabinet.yandex_enabled and oauth.is_yandex_configured:
            providers.append(OAuthProvider.YANDEX)
        # outside the transaction: the network call must not hold a connection
        username: Optional[str] = None
        if telegram and bot.token is not None:
            username = await bot_username(bot)
        return CabinetMethodsDto(
            telegram_webapp=telegram,
            telegram_deeplink=deeplink,
            email=email_sign_in,
            oauth=providers,
            allowed_email_domains=(
                cabinet.allowed_email_domains if cabinet.restrict_email_domains else None
            ),
            captcha=(
                CaptchaWidgetDto(
                    provider=cabinet.captcha_provider, site_key=cabinet.captcha_site_key
                )
                if await captcha_required(cabinet, self._redis)
                and cabinet.captcha_site_key is not None
                else None
            ),
            bot_username=username,
            # without email sign-in the code can't be sent
            email_required=email_sign_in and cabinet.email_required,
        )
