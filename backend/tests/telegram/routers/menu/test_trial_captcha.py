from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.core.constants import USER_KEY
from app.core.enums import Currency
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.subscriptions.dto import GetAvailableTrialDto
from app.modules.subscriptions.trial_captcha import POOL, CaptchaResult
from app.telegram.routers.menu import trial_captcha
from app.telegram.routers.menu.handlers import on_get_trial
from app.telegram.routers.menu.trial_captcha import on_answer
from app.telegram.states import Subscriptions, TrialCheck


@pytest.fixture(autouse=True)
def _runner(monkeypatch: pytest.MonkeyPatch) -> None:
    runner = MagicMock(get=lambda key, **kwargs: key)
    monkeypatch.setattr(trial_captcha, "get_translator", lambda *args: runner)


def _manager() -> MagicMock:
    manager = MagicMock()
    manager.middleware_data = {USER_KEY: MagicMock(id=42)}
    manager.start = AsyncMock()
    manager.done = AsyncMock()
    manager.start_data = {}
    return manager


def _trial() -> GetAvailableTrialDto:
    return GetAvailableTrialDto(
        plan=MagicMock(public_code="trial"),
        is_trial_available=True,
        price=Decimal(0),
        currency=Currency.USD,
    )


async def test_guard_opens_native_dialog() -> None:
    manager = _manager()
    activate = AsyncMock(side_effect=ValidationError("CAPTCHA", code=ErrorCode.CAPTCHA_FAILED))
    await on_get_trial.__dishka_orig_func__(
        MagicMock(answer=AsyncMock()),
        MagicMock(),
        manager,
        get_available_trial=AsyncMock(return_value=_trial()),
        activate_trial_subscription=activate,
        i18n=MagicMock(),
    )
    manager.start.assert_awaited_once_with(TrialCheck.MAIN)


@pytest.mark.parametrize(
    "result", [CaptchaResult.WRONG, CaptchaResult.STALE, CaptchaResult.COOLDOWN]
)
async def test_rejected_answer_never_activates(result: CaptchaResult) -> None:
    manager = _manager()
    activate = AsyncMock()
    captcha = MagicMock(answer=AsyncMock(return_value=result))
    await on_answer.__dishka_orig_func__(
        MagicMock(answer=AsyncMock()),
        MagicMock(),
        manager,
        "nonce-3",
        captcha=captcha,
        get_available_trial=AsyncMock(return_value=_trial()),
        activate_trial_subscription=activate,
        i18n=MagicMock(),
    )
    captcha.answer.assert_awaited_once_with(42, "nonce", POOL[3])
    activate.assert_not_awaited()


async def test_correct_answer_uses_the_normal_activation() -> None:
    manager = _manager()
    activate = AsyncMock(return_value=MagicMock(id=7))
    captcha = MagicMock(answer=AsyncMock(return_value=CaptchaResult.PASSED))
    await on_answer.__dishka_orig_func__(
        MagicMock(answer=AsyncMock()),
        MagicMock(),
        manager,
        "nonce-3",
        captcha=captcha,
        get_available_trial=AsyncMock(return_value=_trial()),
        activate_trial_subscription=activate,
        i18n=MagicMock(),
    )
    activate.assert_awaited_once()
    assert manager.start.await_args.args[0] == Subscriptions.CARD


async def test_checkout_returns_to_confirmation() -> None:
    manager = _manager()
    manager.start_data = {"checkout": True}
    activate = AsyncMock()
    captcha = MagicMock(answer=AsyncMock(return_value=CaptchaResult.PASSED))
    await on_answer.__dishka_orig_func__(
        MagicMock(answer=AsyncMock()),
        MagicMock(),
        manager,
        "nonce-3",
        captcha=captcha,
        get_available_trial=AsyncMock(),
        activate_trial_subscription=activate,
        i18n=MagicMock(),
    )
    manager.done.assert_awaited_once()
    activate.assert_not_awaited()


@pytest.mark.parametrize("item_id", ["nonce-99", "nonce-x", "nonce"])
async def test_forged_answer_is_ignored(item_id: str) -> None:
    captcha = MagicMock(answer=AsyncMock())
    await on_answer.__dishka_orig_func__(
        MagicMock(answer=AsyncMock()),
        MagicMock(),
        _manager(),
        item_id,
        captcha=captcha,
        get_available_trial=AsyncMock(),
        activate_trial_subscription=AsyncMock(),
        i18n=MagicMock(),
    )
    captcha.answer.assert_not_awaited()
