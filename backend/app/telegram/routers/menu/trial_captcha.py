import asyncio
from typing import Any

from aiogram.enums import ContentType, ParseMode
from aiogram.types import CallbackQuery
from aiogram_dialog import DialogManager, Window
from aiogram_dialog.api.entities import MediaAttachment
from aiogram_dialog.widgets.kbd import Cancel, Group, Select
from aiogram_dialog.widgets.media import DynamicMedia
from aiogram_dialog.widgets.text import Format
from dishka import FromDishka
from dishka.integrations.aiogram_dialog import inject
from fluentogram import TranslatorHub
from loguru import logger
from redis.exceptions import RedisError

from app.core.constants import USER_KEY
from app.modules.subscriptions import (
    ActivateTrialSubscriptionUseCase,
    CaptchaResult,
    GetAvailableTrialUseCase,
    TrialCaptcha,
)
from app.modules.users import UserDto
from app.telegram.dialogs.rendering import render_window_text
from app.telegram.i18n import get_translator
from app.telegram.routers.menu.handlers import activate_menu_trial
from app.telegram.routers.menu.trial_captcha_image import image_path
from app.telegram.states import MainMenu


@inject
async def captcha_getter(
    dialog_manager: DialogManager,
    captcha: FromDishka[TrialCaptcha],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    runner = get_translator(i18n, user)
    data: dict[str, Any] = {"back": runner.get("btn-trial-captcha-back"), "options": []}
    try:
        challenge = await captcha.challenge(user.id)
        if challenge is None:
            data["text"] = render_window_text(runner, "msg-trial-captcha-cooldown")
            return data
        data["image"] = MediaAttachment(
            ContentType.PHOTO, path=await asyncio.to_thread(image_path, challenge)
        )
        data["text"] = render_window_text(runner, "msg-trial-captcha")
        data["options"] = [
            {"id": f"{challenge.nonce}-{shape}", "label": runner.get(f"btn-trial-captcha-{shape}")}
            for shape in challenge.options
        ]
    except (RedisError, OSError, ValueError):
        logger.warning(f"{user.log} Trial CAPTCHA unavailable")
        data["text"] = render_window_text(runner, "msg-trial-captcha-unavailable")
    return data


@inject
async def on_answer(
    callback: CallbackQuery,
    widget: Select[str],
    dialog_manager: DialogManager,
    item_id: str,
    captcha: FromDishka[TrialCaptcha],
    get_available_trial: FromDishka[GetAvailableTrialUseCase],
    activate_trial_subscription: FromDishka[ActivateTrialSubscriptionUseCase],
    i18n: FromDishka[TranslatorHub],
) -> None:
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    runner = get_translator(i18n, user)
    nonce, _, choice = item_id.partition("-")
    try:
        result = await captcha.answer(user.id, nonce, choice)
    except RedisError:
        await callback.answer(runner.get("msg-trial-captcha-unavailable"), show_alert=True)
        return
    if result == CaptchaResult.PASSED:
        start_data = dialog_manager.start_data
        if isinstance(start_data, dict) and start_data.get("checkout"):
            await callback.answer(runner.get("msg-trial-captcha-passed"))
            await dialog_manager.done()
        else:
            await activate_menu_trial(
                callback, dialog_manager, get_available_trial, activate_trial_subscription, i18n
            )
        return
    await callback.answer(
        runner.get(f"msg-trial-captcha-{result.value.lower()}"),
        show_alert=result == CaptchaResult.COOLDOWN,
    )


captcha_window = Window(
    DynamicMedia("image", when="image"),
    Format("{text}"),
    Group(
        Select(
            Format("{item[label]}"),
            id="trial_answer",
            item_id_getter=lambda item: item["id"],
            items="options",
            on_click=on_answer,  # type: ignore[arg-type]
        ),
        width=2,
    ),
    Cancel(Format("{back}"), id="trial_back"),
    parse_mode=ParseMode.HTML,
    state=MainMenu.CAPTCHA,
    getter=captcha_getter,
)
