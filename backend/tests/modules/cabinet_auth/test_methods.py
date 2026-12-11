import pytest
from redis.asyncio import Redis

from app.core.config import AppConfig
from app.core.config.cabinet import CabinetConfig
from app.core.db.uow import UnitOfWork
from app.core.enums import CaptchaMode, OAuthProvider
from app.modules.cabinet_auth import keep_surge_captcha_on
from app.modules.cabinet_auth.usecases import GetCabinetMethodsUseCase
from app.modules.settings.dto import (
    UpdateBotSettingsDto,
    UpdateCabinetAuthSettingsDto,
    UpdateEmailSettingsDto,
    UpdateOAuthSettingsDto,
)
from app.modules.settings.repository import SettingsRepository


@pytest.fixture
def cabinet_config(config: AppConfig) -> AppConfig:
    return config.model_copy(update={"cabinet": CabinetConfig(domain="cabinet.example.com")})


async def test_methods_empty_by_default(
    settings_repository: SettingsRepository,
    cabinet_config: AppConfig,
    uow: UnitOfWork,
    redis: Redis,
) -> None:
    methods = await GetCabinetMethodsUseCase(
        settings_repository, cabinet_config, uow, redis
    ).execute()
    assert (methods.telegram_webapp, methods.email, methods.oauth) == (False, False, [])


async def test_enabled_method_hidden_until_configured(
    settings_repository: SettingsRepository,
    cabinet_config: AppConfig,
    uow: UnitOfWork,
    redis: Redis,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _username(token: str, proxy: object) -> str:
        return "shop_bot"

    monkeypatch.setattr("app.modules.settings.telegram_status.fetch_bot_username", _username)
    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(telegram_enabled=True)
        )
    methods = await GetCabinetMethodsUseCase(
        settings_repository, cabinet_config, uow, redis
    ).execute()
    assert not methods.telegram_webapp

    async with uow:
        await settings_repository.update_bot_settings(
            UpdateBotSettingsDto(token="1:abc", secret_token="s")
        )
    methods = await GetCabinetMethodsUseCase(
        settings_repository, cabinet_config, uow, redis
    ).execute()
    assert methods.telegram_webapp and methods.bot_username == "shop_bot"
    # the bot sign-in link has its own switch: off, the Mini App is the only way in
    assert not methods.telegram_deeplink

    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(telegram_deeplink_enabled=True)
        )
    methods = await GetCabinetMethodsUseCase(
        settings_repository, cabinet_config, uow, redis
    ).execute()
    assert methods.telegram_deeplink


async def test_email_method_needs_smtp(
    settings_repository: SettingsRepository,
    cabinet_config: AppConfig,
    uow: UnitOfWork,
    redis: Redis,
) -> None:
    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(email_enabled=True)
        )
        await settings_repository.update_email_settings(
            UpdateEmailSettingsDto(host="smtp.example.com", from_address="a@b.c")
        )
    assert (
        await GetCabinetMethodsUseCase(settings_repository, cabinet_config, uow, redis).execute()
    ).email


async def test_oauth_providers_need_cabinet_flag_and_credentials(
    settings_repository: SettingsRepository,
    cabinet_config: AppConfig,
    uow: UnitOfWork,
    redis: Redis,
) -> None:
    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(
                telegram_enabled=True, google_enabled=True, yandex_enabled=True
            )
        )
        await settings_repository.update_oauth_settings(
            UpdateOAuthSettingsDto(
                telegram_client_id="t",
                telegram_client_secret="t",
                google_client_id="g",
                google_client_secret="g",
            )
        )
    methods = await GetCabinetMethodsUseCase(
        settings_repository, cabinet_config, uow, redis
    ).execute()
    assert methods.oauth == [OAuthProvider.GOOGLE]

    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(telegram_oauth_enabled=True)
        )
    methods = await GetCabinetMethodsUseCase(
        settings_repository, cabinet_config, uow, redis
    ).execute()
    assert methods.oauth == [OAuthProvider.TELEGRAM, OAuthProvider.GOOGLE]

    async with uow:
        await settings_repository.update_oauth_settings(
            UpdateOAuthSettingsDto(yandex_client_id="y", yandex_client_secret="y")
        )
    methods = await GetCabinetMethodsUseCase(
        settings_repository, cabinet_config, uow, redis
    ).execute()
    assert methods.oauth == [OAuthProvider.TELEGRAM, OAuthProvider.GOOGLE, OAuthProvider.YANDEX]


async def test_oauth_list_is_empty_without_cabinet_url(
    settings_repository: SettingsRepository, config: AppConfig, uow: UnitOfWork, redis: Redis
) -> None:
    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(google_enabled=True)
        )
        await settings_repository.update_oauth_settings(
            UpdateOAuthSettingsDto(google_client_id="g", google_client_secret="g")
        )
    no_url = config.model_copy(update={"cabinet": CabinetConfig(domain=None)})
    assert (
        await GetCabinetMethodsUseCase(settings_repository, no_url, uow, redis).execute()
    ).oauth == []


async def test_methods_expose_allowed_domains(
    settings_repository: SettingsRepository,
    cabinet_config: AppConfig,
    uow: UnitOfWork,
    redis: Redis,
) -> None:
    use_case = GetCabinetMethodsUseCase(settings_repository, cabinet_config, uow, redis)
    methods = await use_case.execute()
    assert (
        methods.allowed_email_domains is not None and "gmail.com" in methods.allowed_email_domains
    )

    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(restrict_email_domains=False)
        )
    assert (await use_case.execute()).allowed_email_domains is None


async def test_email_required_only_while_email_sign_in_works(
    settings_repository: SettingsRepository,
    cabinet_config: AppConfig,
    uow: UnitOfWork,
    redis: Redis,
) -> None:
    async def methods_email_required() -> bool:
        use_case = GetCabinetMethodsUseCase(settings_repository, cabinet_config, uow, redis)
        return (await use_case.execute()).email_required

    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(email_enabled=True, email_required=True)
        )
    # no SMTP: no way to send the code
    assert not await methods_email_required()

    async with uow:
        await settings_repository.update_email_settings(
            UpdateEmailSettingsDto(host="smtp.example.com", from_address="a@b.c")
        )
    assert await methods_email_required()

    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(email_enabled=False)
        )
    assert not await methods_email_required()


async def test_surge_mode_shows_the_captcha_only_during_a_surge(
    settings_repository: SettingsRepository,
    cabinet_config: AppConfig,
    uow: UnitOfWork,
    redis: Redis,
    _clean_redis: None,
) -> None:
    async with uow:
        await settings_repository.update_cabinet_auth_settings(
            UpdateCabinetAuthSettingsDto(
                captcha_enabled=True,
                captcha_mode=CaptchaMode.SURGE,
                captcha_site_key="site",
                captcha_secret_key="secret",
            )
        )
    use_case = GetCabinetMethodsUseCase(settings_repository, cabinet_config, uow, redis)
    assert (await use_case.execute()).captcha is None

    await keep_surge_captcha_on(redis)
    assert (await use_case.execute()).captcha is not None
