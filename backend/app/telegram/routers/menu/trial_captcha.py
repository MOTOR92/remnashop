import asyncio
from typing import Any

from aiogram.enums import ContentType, ParseMode
from aiogram.types import CallbackQuery
from aiogram_dialog import Dialog, DialogManager, Window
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
from app.core.utils.telegram_text import premium_emoji_glyphs
from app.modules.subscriptions import (
    POOL,
    ActivateTrialSubscriptionUseCase,
    CaptchaResult,
    GetAvailableTrialUseCase,
    TrialCaptcha,
)
from app.modules.users import UserDto
from app.telegram.dialogs.rendering import LabelIcon, label_with_icon, render_window_text
from app.telegram.i18n import get_translator
from app.telegram.routers.menu.handlers import activate_menu_trial
from app.telegram.routers.menu.trial_captcha_image import image_path
from app.telegram.states import TrialCheck


@inject
async def captcha_getter(
    dialog_manager: DialogManager,
    captcha: FromDishka[TrialCaptcha],
    i18n: FromDishka[TranslatorHub],
    **kwargs: Any,
) -> dict[str, Any]:
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    runner = get_translator(i18n, user)
    data: dict[str, Any] = {"back": label_with_icon(runner, "btn-back.general"), "options": []}
    try:
        challenge = await captcha.challenge(user.id)
        if challenge is None:
            data["text"] = render_window_text(runner, "msg-trial-captcha-cooldown")
            return data
        attempts = await captcha.attempts_left(user.id)
        data["image"] = MediaAttachment(
            ContentType.PHOTO, path=await asyncio.to_thread(image_path, challenge)
        )
        data["text"] = render_window_text(runner, "msg-trial-captcha", attempts=attempts)
        # the emoji is the label: nothing to translate; its pool index keeps callback data ASCII
        data["options"] = [
            {"id": f"{challenge.nonce}-{POOL.index(emoji)}", "label": emoji}
            for emoji in challenge.options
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
    nonce, _, index = item_id.partition("-")
    if not index.isdigit() or int(index) >= len(POOL):
        await callback.answer()
        return
    try:
        result = await captcha.answer(user.id, nonce, POOL[int(index)])
    except RedisError:
        text = runner.get("ntf-trial-captcha.unavailable")
        await callback.answer(premium_emoji_glyphs(text), show_alert=True)
        return
    if result == CaptchaResult.PASSED:
        start_data = dialog_manager.start_data
        if isinstance(start_data, dict) and start_data.get("checkout"):
            await callback.answer(premium_emoji_glyphs(runner.get("ntf-trial-captcha.passed")))
            await dialog_manager.done()
        else:
            await activate_menu_trial(
                callback, dialog_manager, get_available_trial, activate_trial_subscription, i18n
            )
        return
    text = runner.get(f"ntf-trial-captcha.{result.value.lower()}")
    await callback.answer(premium_emoji_glyphs(text), show_alert=result == CaptchaResult.COOLDOWN)


router = Dialog(
    Window(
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
            width=4,
        ),
        Cancel(Format("{back}"), style=LabelIcon("back"), id="trial_back"),
        parse_mode=ParseMode.HTML,
        state=TrialCheck.MAIN,
        getter=captcha_getter,
    ),
)
