from datetime import datetime
from typing import Final, Optional, TypeVar

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db.models.access_settings import AccessSettings
from app.core.db.models.appearance_settings import AppearanceSettings
from app.core.db.models.bot_command import BotCommand
from app.core.db.models.bot_requirements import BotRequirements
from app.core.db.models.bot_settings import BotSettings
from app.core.db.models.cabinet_auth_settings import CabinetAuthSettings
from app.core.db.models.email_settings import EmailSettings
from app.core.db.models.grace_settings import GraceSettings
from app.core.db.models.oauth_settings import OAuthSettings
from app.core.db.models.shop_settings import ShopSettings
from app.core.db.partial_update import apply_partial_update
from app.core.db.singleton import SINGLETON_ID, get_or_create_singleton
from app.core.enums import SmtpSecurity
from app.core.utils.time import datetime_now
from app.modules.settings.dto import (
    AccessSettingsDto,
    AppearanceImageKind,
    AppearanceSettingsDto,
    AppearanceTarget,
    BotCommandDto,
    BotRequirementsDto,
    BotSettingsDto,
    CabinetAuthSettingsDto,
    EmailSettingsDto,
    GraceSettingsDto,
    OAuthSettingsDto,
    ShopSettingsDto,
    UpdateAccessSettingsDto,
    UpdateAppearanceSettingsDto,
    UpdateBotRequirementsDto,
    UpdateBotSettingsDto,
    UpdateCabinetAuthSettingsDto,
    UpdateEmailSettingsDto,
    UpdateGraceSettingsDto,
    UpdateOAuthSettingsDto,
    UpdateShopSettingsDto,
)

# pg_advisory_xact_lock key serializing replace_bot_commands: DELETE without
# WHERE re-evaluates its rows after a lock wait, so two concurrent
# replacements would otherwise both insert.
_BOT_COMMANDS_LOCK_KEY: Final[int] = 8221937

_APPEARANCE_ROW_IDS: Final[dict[AppearanceTarget, int]] = {
    AppearanceTarget.DASHBOARD: SINGLETON_ID,
    AppearanceTarget.CABINET: 2,
}
_APPEARANCE_UPDATE_SKIP: Final[frozenset[str]] = frozenset({"target"})
_CLEARABLE_EMAIL_FIELDS: Final[tuple[str, ...]] = (
    "username",
    "from_name",
    "bulk_username",
    "bulk_from_name",
)

_SingletonRow = TypeVar(
    "_SingletonRow",
    BotSettings,
    OAuthSettings,
    ShopSettings,
    AccessSettings,
    BotRequirements,
    EmailSettings,
    CabinetAuthSettings,
)


class SettingsRepository:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def _get_or_create_singleton(self, model: type[_SingletonRow]) -> _SingletonRow:
        return await get_or_create_singleton(self.session, model, SINGLETON_ID)

    def _to_bot_dto(self, row: Optional[BotSettings]) -> BotSettingsDto:
        if row is None:
            return BotSettingsDto()
        return BotSettingsDto.model_validate(row, from_attributes=True)

    async def get_bot_settings(self) -> BotSettingsDto:
        row = await self.session.get(BotSettings, SINGLETON_ID)
        return self._to_bot_dto(row)

    async def update_bot_settings(self, data: UpdateBotSettingsDto) -> BotSettingsDto:
        row = await self._get_or_create_singleton(BotSettings)
        apply_partial_update(row, data)

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_bot_dto(row)

    async def set_bot_username(self, username: Optional[str]) -> None:
        row = await self._get_or_create_singleton(BotSettings)
        row.username = username
        await self.session.flush()

    async def set_bot_commands_hash(self, commands_hash: Optional[str]) -> None:
        row = await self._get_or_create_singleton(BotSettings)
        row.commands_hash = commands_hash
        await self.session.flush()

    async def set_bot_proxy_url(self, proxy_url: Optional[str]) -> BotSettingsDto:
        row = await self._get_or_create_singleton(BotSettings)
        row.proxy_url = proxy_url

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_bot_dto(row)

    def _to_shop_dto(self, row: Optional[ShopSettings]) -> ShopSettingsDto:
        if row is None:
            return ShopSettingsDto()
        return ShopSettingsDto.model_validate(row, from_attributes=True)

    async def get_shop_settings(self) -> ShopSettingsDto:
        row = await self.session.get(ShopSettings, SINGLETON_ID)
        return self._to_shop_dto(row)

    async def update_shop_settings(self, data: UpdateShopSettingsDto) -> ShopSettingsDto:
        # a fresh row starts at the cap a missing row reads as, not NULL (unlimited)
        row = await get_or_create_singleton(
            self.session,
            ShopSettings,
            SINGLETON_ID,
            max_active_subscriptions=ShopSettingsDto().max_active_subscriptions,
        )
        for name in data.fields_set:
            setattr(row, name, getattr(data, name))

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_shop_dto(row)

    def _to_grace_dto(self, row: Optional[GraceSettings]) -> GraceSettingsDto:
        if row is None:
            return GraceSettingsDto()
        return GraceSettingsDto.model_validate(row, from_attributes=True)

    async def get_grace_settings(self) -> GraceSettingsDto:
        row = await self.session.get(GraceSettings, SINGLETON_ID)
        return self._to_grace_dto(row)

    async def update_grace_settings(self, data: UpdateGraceSettingsDto) -> GraceSettingsDto:
        row = await get_or_create_singleton(self.session, GraceSettings, SINGLETON_ID)
        for name in data.fields_set:
            setattr(row, name, getattr(data, name))

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_grace_dto(row)

    def _to_access_dto(self, row: Optional[AccessSettings]) -> AccessSettingsDto:
        if row is None:
            return AccessSettingsDto()
        return AccessSettingsDto.model_validate(row, from_attributes=True)

    async def get_bot_requirements(self) -> BotRequirementsDto:
        row = await self.session.get(BotRequirements, SINGLETON_ID)
        if row is None:
            return BotRequirementsDto()
        return BotRequirementsDto.model_validate(row, from_attributes=True)

    async def update_bot_requirements(self, data: UpdateBotRequirementsDto) -> BotRequirementsDto:
        row = await self._get_or_create_singleton(BotRequirements)
        row.channel_required = data.channel_required
        row.channel_id = data.channel_id
        row.channel_url = data.channel_url
        row.trial_channel_guard = data.trial_channel_guard
        if data.trial_captcha_enabled is not None:
            row.trial_captcha_enabled = data.trial_captcha_enabled
        if data.trial_captcha_mode is not None:
            row.trial_captcha_mode = data.trial_captcha_mode
        row.revoke_trial_on_channel_leave = data.revoke_trial_on_channel_leave
        row.revoke_trial_on_bot_block = data.revoke_trial_on_bot_block

        await self.session.flush()
        await self.session.refresh(row)
        return BotRequirementsDto.model_validate(row, from_attributes=True)

    async def get_access_settings(self) -> AccessSettingsDto:
        row = await self.session.get(AccessSettings, SINGLETON_ID)
        return self._to_access_dto(row)

    async def update_access_settings(self, data: UpdateAccessSettingsDto) -> AccessSettingsDto:
        row = await self._get_or_create_singleton(AccessSettings)
        apply_partial_update(row, data)

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_access_dto(row)

    def _to_email_dto(self, row: Optional[EmailSettings]) -> EmailSettingsDto:
        if row is None:
            return EmailSettingsDto()
        return EmailSettingsDto.model_validate(row, from_attributes=True)

    async def get_email_settings(self) -> EmailSettingsDto:
        row = await self.session.get(EmailSettings, SINGLETON_ID)
        return self._to_email_dto(row)

    async def update_email_settings(self, data: UpdateEmailSettingsDto) -> EmailSettingsDto:
        row = await self._get_or_create_singleton(EmailSettings)
        apply_partial_update(row, data)
        # None means "not sent" in an update, so a cleared field arrives as ""
        for name in _CLEARABLE_EMAIL_FIELDS:
            if getattr(row, name) == "":
                setattr(row, name, None)

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_email_dto(row)

    async def reset_email_settings(self) -> EmailSettingsDto:
        row = await self._get_or_create_singleton(EmailSettings)
        row.host = None
        row.port = 587
        row.security = SmtpSecurity.STARTTLS
        row.username = None
        row.password = None
        row.from_address = None
        row.from_name = None
        await self.session.flush()
        await self.session.refresh(row)
        return self._to_email_dto(row)

    async def reset_bulk_email_settings(self) -> EmailSettingsDto:
        row = await self._get_or_create_singleton(EmailSettings)
        row.bulk_host = None
        row.bulk_port = 587
        row.bulk_security = SmtpSecurity.STARTTLS
        row.bulk_username = None
        row.bulk_password = None
        row.bulk_from_address = None
        row.bulk_from_name = None
        await self.session.flush()
        await self.session.refresh(row)
        return self._to_email_dto(row)

    def _to_cabinet_auth_dto(self, row: Optional[CabinetAuthSettings]) -> CabinetAuthSettingsDto:
        if row is None:
            return CabinetAuthSettingsDto()
        return CabinetAuthSettingsDto.model_validate(row, from_attributes=True)

    async def get_cabinet_auth_settings(self) -> CabinetAuthSettingsDto:
        row = await self.session.get(CabinetAuthSettings, SINGLETON_ID)
        return self._to_cabinet_auth_dto(row)

    async def update_cabinet_auth_settings(
        self, data: UpdateCabinetAuthSettingsDto
    ) -> CabinetAuthSettingsDto:
        row = await self._get_or_create_singleton(CabinetAuthSettings)
        apply_partial_update(row, data)

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_cabinet_auth_dto(row)

    async def set_review_access(
        self, login: Optional[str], password: Optional[str], expires_at: Optional[datetime]
    ) -> CabinetAuthSettingsDto:
        row = await self._get_or_create_singleton(CabinetAuthSettings)
        row.review_login = login
        row.review_password = password
        row.review_expires_at = expires_at
        await self.session.flush()
        await self.session.refresh(row)
        return self._to_cabinet_auth_dto(row)

    def _to_oauth_dto(self, row: Optional[OAuthSettings]) -> OAuthSettingsDto:
        if row is None:
            return OAuthSettingsDto()
        return OAuthSettingsDto.model_validate(row, from_attributes=True)

    async def get_oauth_settings(self) -> OAuthSettingsDto:
        row = await self.session.get(OAuthSettings, SINGLETON_ID)
        return self._to_oauth_dto(row)

    async def lock_oauth_settings(self, *, exclusive: bool) -> OAuthSettingsDto:
        # the issuer is read and acted on under one lock: a save and a callback can't interleave
        await self._get_or_create_singleton(OAuthSettings)
        stmt = (
            select(OAuthSettings)
            .where(OAuthSettings.id == SINGLETON_ID)
            .execution_options(populate_existing=True)
        )
        row = await self.session.scalar(
            stmt.with_for_update() if exclusive else stmt.with_for_update(read=True)
        )
        return self._to_oauth_dto(row)

    async def clear_owner_claim(self) -> None:
        await self.session.execute(
            update(OAuthSettings)
            .where(OAuthSettings.id == SINGLETON_ID)
            .values(owner_claim_pending=False)
        )

    async def update_oauth_settings(self, data: UpdateOAuthSettingsDto) -> OAuthSettingsDto:
        row = await self._get_or_create_singleton(OAuthSettings)

        apply_partial_update(row, data)

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_oauth_dto(row)

    def _to_appearance_dto(self, row: Optional[AppearanceSettings]) -> AppearanceSettingsDto:
        if row is None:
            return AppearanceSettingsDto()

        return AppearanceSettingsDto(
            id=row.id,
            brand_name=row.brand_name,
            primary_color=row.primary_color,
            shader_base=row.shader_base,
            shader_tones=row.shader_tones,
            shader_enabled=row.shader_enabled,
            snow_enabled=row.snow_enabled,
            snow_drifts_enabled=row.snow_drifts_enabled,
            has_logo=row.logo_extension is not None,
            has_favicon=row.favicon_extension is not None,
            has_app_icon=row.app_icon_extension is not None,
            logo_content_type=row.logo_content_type,
            favicon_content_type=row.favicon_content_type,
            app_icon_content_type=row.app_icon_content_type,
            created_at=row.created_at,
            updated_at=row.updated_at,
        )

    async def _get_or_create_appearance(self, target: AppearanceTarget) -> AppearanceSettings:
        return await get_or_create_singleton(
            self.session, AppearanceSettings, _APPEARANCE_ROW_IDS[target]
        )

    async def get_appearance_settings(self, target: AppearanceTarget) -> AppearanceSettingsDto:
        row = await self.session.get(AppearanceSettings, _APPEARANCE_ROW_IDS[target])
        return self._to_appearance_dto(row)

    async def update_appearance_settings(
        self, data: UpdateAppearanceSettingsDto
    ) -> AppearanceSettingsDto:
        row = await self._get_or_create_appearance(data.target)
        apply_partial_update(row, data, skip=_APPEARANCE_UPDATE_SKIP)
        if row.shader_base == "":
            row.shader_base = None
        if row.shader_tones is not None and all(tone is None for tone in row.shader_tones):
            row.shader_tones = None

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_appearance_dto(row)

    async def reset_appearance_settings(self, target: AppearanceTarget) -> AppearanceSettingsDto:
        row = await self._get_or_create_appearance(target)

        row.brand_name = None
        row.primary_color = None
        row.shader_base = None
        row.shader_tones = None
        row.shader_enabled = True
        row.snow_enabled = False
        row.snow_drifts_enabled = False

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_appearance_dto(row)

    async def find_appearance_image_meta(
        self, target: AppearanceTarget, kind: AppearanceImageKind
    ) -> Optional[tuple[str, str]]:
        row = await self.session.get(AppearanceSettings, _APPEARANCE_ROW_IDS[target])
        if row is None:
            return None

        extension = getattr(row, f"{kind}_extension")
        content_type = getattr(row, f"{kind}_content_type")
        if extension is None or content_type is None:
            return None
        return extension, content_type

    async def set_appearance_image(
        self, target: AppearanceTarget, kind: AppearanceImageKind, content_type: str, extension: str
    ) -> AppearanceSettingsDto:
        row = await self._get_or_create_appearance(target)

        setattr(row, f"{kind}_content_type", content_type)
        setattr(row, f"{kind}_extension", extension)
        # same format again changes no column, and image URLs are versioned by updated_at
        row.updated_at = datetime_now()

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_appearance_dto(row)

    async def clear_appearance_image(
        self, target: AppearanceTarget, kind: AppearanceImageKind
    ) -> AppearanceSettingsDto:
        row = await self._get_or_create_appearance(target)

        setattr(row, f"{kind}_content_type", None)
        setattr(row, f"{kind}_extension", None)

        await self.session.flush()
        await self.session.refresh(row)
        return self._to_appearance_dto(row)

    def _to_command_dto(self, row: BotCommand) -> BotCommandDto:
        return BotCommandDto.model_validate(row, from_attributes=True)

    async def list_bot_commands(self) -> list[BotCommandDto]:
        result = await self.session.execute(select(BotCommand).order_by(BotCommand.sort_order))
        return [self._to_command_dto(row) for row in result.scalars()]

    async def replace_bot_commands(self, commands: list[tuple[str, bool]]) -> list[BotCommandDto]:
        await self.session.execute(select(func.pg_advisory_xact_lock(_BOT_COMMANDS_LOCK_KEY)))

        await self.session.execute(delete(BotCommand))

        rows = [
            BotCommand(command=command, sort_order=index, enabled=enabled)
            for index, (command, enabled) in enumerate(commands)
        ]
        self.session.add_all(rows)

        await self.session.flush()
        result = await self.session.execute(select(BotCommand).order_by(BotCommand.sort_order))
        return [self._to_command_dto(row) for row in result.scalars()]
