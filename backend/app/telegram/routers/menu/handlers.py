from aiogram import Router
from aiogram.enums import ParseMode
from aiogram.filters import Command, CommandStart
from aiogram.types import CallbackQuery, Message, ReplyKeyboardRemove
from aiogram_dialog import DialogManager, ShowMode, StartMode
from aiogram_dialog.widgets.kbd import Keyboard
from dishka import FromDishka
from dishka.integrations.aiogram_dialog import inject
from fluentogram import TranslatorHub
from loguru import logger
from remnapy.enums import TrafficLimitStrategy

from app.core.constants import USER_KEY
from app.core.enums import PurchaseType
from app.core.error_codes import ErrorCode
from app.core.exceptions import NotFoundError, ValidationError
from app.core.utils.telegram_text import premium_emoji_glyphs
from app.core.utils.time import datetime_now
from app.modules.subscriptions import (
    ActivateTrialDto,
    ActivateTrialSubscriptionUseCase,
    GetAvailableTrialUseCase,
    GetTrafficResetAnchorUseCase,
    ListOwnActiveSubscriptionsUseCase,
    ListOwnSubscriptionsUseCase,
    next_traffic_reset,
)
from app.modules.users import UserDto
from app.telegram.dialogs.context import SELECTED_SUBSCRIPTION_KEY
from app.telegram.dialogs.rendering import render_window_text
from app.telegram.i18n import format_wait, get_translator
from app.telegram.notice import answer_notice
from app.telegram.routers.menu.getters import connect_problem, menu_subscription
from app.telegram.routers.purchase.handlers import PLAN_CODE_KEY
from app.telegram.states import MainMenu, Purchase, Subscriptions, TrialCheck

router = Router(name=__name__)


@router.message(CommandStart())
async def on_start_command(
    message: Message,
    user: UserDto,
    dialog_manager: DialogManager,
    remove_reply_keyboard: bool,
    i18n: FromDishka[TranslatorHub],
) -> None:
    logger.info(f"{user.log} Started menu dialog")
    if remove_reply_keyboard:
        # stays in the chat: a client rebuilding its cache takes the keyboard
        # from the latest message that set one, and an old bot's would win again
        await message.answer(
            render_window_text(get_translator(i18n, user), "msg-start-welcome"),
            parse_mode=ParseMode.HTML,
            reply_markup=ReplyKeyboardRemove(),
        )
    await dialog_manager.start(
        state=MainMenu.MAIN,
        mode=StartMode.RESET_STACK,
        show_mode=ShowMode.DELETE_AND_SEND,
    )


@router.message(Command("paysupport"))
async def on_paysupport_command(
    message: Message, user: UserDto, i18n: FromDishka[TranslatorHub]
) -> None:
    logger.info(f"{user.log} Called '/paysupport' command")
    await message.answer(
        render_window_text(get_translator(i18n, user), "msg-paysupport"),
        parse_mode=ParseMode.HTML,
    )


@inject
async def on_get_trial(
    callback: CallbackQuery,
    widget: Keyboard,
    dialog_manager: DialogManager,
    get_available_trial: FromDishka[GetAvailableTrialUseCase],
    activate_trial_subscription: FromDishka[ActivateTrialSubscriptionUseCase],
    i18n: FromDishka[TranslatorHub],
) -> None:
    await activate_menu_trial(
        callback, dialog_manager, get_available_trial, activate_trial_subscription, i18n
    )


async def activate_menu_trial(
    callback: CallbackQuery,
    dialog_manager: DialogManager,
    get_available_trial: GetAvailableTrialUseCase,
    activate_trial_subscription: ActivateTrialSubscriptionUseCase,
    i18n: TranslatorHub,
) -> None:
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    runner = get_translator(i18n, user)
    result = await get_available_trial(user)

    if result.plan is None or not result.is_trial_available:
        await answer_notice(callback, runner.get("ntf-common.trial-unavailable"))
        return

    if not result.is_free:
        # a paid trial is bought like any plan, opened the way a plan link opens it
        await dialog_manager.start(
            Purchase.PLAN,
            data={"purchase_type": PurchaseType.NEW.value, PLAN_CODE_KEY: result.plan.public_code},
        )
        return

    try:
        subscription = await activate_trial_subscription(user, ActivateTrialDto())
    except ValidationError as error:
        if error.code == ErrorCode.CAPTCHA_FAILED:
            await callback.answer()
            await dialog_manager.start(TrialCheck.MAIN)
            return
        logger.exception(f"{user.log} Trial activation failed")
        await answer_notice(callback, runner.get("ntf-common.trial-unavailable"))
        return
    except NotFoundError:
        logger.exception(f"{user.log} Trial activation failed")
        await answer_notice(callback, runner.get("ntf-common.trial-unavailable"))
        return

    await answer_notice(callback, runner.get("ntf-common.trial-activated"))
    # its card, where "Connect" is, whatever the menu shows
    await dialog_manager.start(
        Subscriptions.CARD,
        data={SELECTED_SUBSCRIPTION_KEY: subscription.id},
        mode=StartMode.RESET_STACK,
    )


@inject
async def on_show_connect_problem(
    callback: CallbackQuery,
    widget: Keyboard,
    dialog_manager: DialogManager,
    list_own_active_subscriptions: FromDishka[ListOwnActiveSubscriptionsUseCase],
    list_own_subscriptions: FromDishka[ListOwnSubscriptionsUseCase],
    get_traffic_reset_anchor: FromDishka[GetTrafficResetAnchorUseCase],
    i18n: FromDishka[TranslatorHub],
) -> None:
    user: UserDto = dialog_manager.middleware_data[USER_KEY]
    active = await list_own_active_subscriptions(user)
    subscription = menu_subscription(
        active[0] if active else None, await list_own_subscriptions(user)
    )
    problem = connect_problem(subscription)
    if subscription is None or not problem:
        # working again since the menu was drawn: redrawn with "Connect"
        await dialog_manager.show()
        return
    runner = get_translator(i18n, user)
    anchor = None
    if subscription.traffic_limit_strategy is TrafficLimitStrategy.MONTH_ROLLING:
        anchor = await get_traffic_reset_anchor(user, subscription.id)
    reset = next_traffic_reset(subscription.traffic_limit_strategy, anchor, datetime_now())
    text = runner.get(
        "ntf-common.connect-not-available",
        status=problem,
        is_trial=int(subscription.is_trial),
        reset_in=format_wait(runner, reset) if reset is not None else "none",
    )
    await callback.answer(premium_emoji_glyphs(text), show_alert=True)
