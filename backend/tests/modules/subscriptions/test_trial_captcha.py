import asyncio
from unittest.mock import AsyncMock

import pytest
from redis.asyncio import Redis
from redis.exceptions import ConnectionError

from app.core.enums import CaptchaMode
from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.settings import BotRequirementsDto, keep_surge_captcha_on
from app.modules.subscriptions.trial_captcha import (
    CHALLENGE_TTL_S,
    COOLDOWN_S,
    MAX_FAILS,
    OPTIONS,
    PASS_TTL_S,
    POOL,
    CaptchaResult,
    TrialCaptcha,
)

_ALWAYS = BotRequirementsDto(trial_captcha_enabled=True, trial_captcha_mode=CaptchaMode.ALWAYS)
_SURGE = BotRequirementsDto(trial_captcha_enabled=True, trial_captcha_mode=CaptchaMode.SURGE)


async def _pass(captcha: TrialCaptcha, user_id: int) -> None:
    challenge = await captcha.challenge(user_id)
    assert challenge is not None
    assert await captcha.answer(user_id, challenge.nonce, challenge.answer) == CaptchaResult.PASSED


async def test_challenge_draws_from_the_pool(redis: Redis) -> None:
    challenge = await TrialCaptcha(redis).challenge(40)
    assert challenge is not None
    assert len(set(challenge.options)) == OPTIONS
    assert challenge.answer in challenge.options
    assert set(challenge.options) <= set(POOL)


async def test_correct_and_duplicate(redis: Redis) -> None:
    captcha = TrialCaptcha(redis)
    challenge = await captcha.challenge(41)
    assert challenge is not None
    results = await asyncio.gather(
        captcha.answer(41, challenge.nonce, challenge.answer),
        captcha.answer(41, challenge.nonce, challenge.answer),
    )
    assert sorted(results) == [CaptchaResult.PASSED, CaptchaResult.STALE]
    await captcha.ensure_passed(41, _ALWAYS)
    assert 0 < await redis.ttl(captcha._keys(41)[2]) <= PASS_TTL_S
    with pytest.raises(ValidationError):
        await captcha.ensure_passed(42, _ALWAYS)


async def test_wrong_and_expired(redis: Redis) -> None:
    captcha = TrialCaptcha(redis)
    challenge = await captcha.challenge(43)
    assert challenge is not None
    assert 0 < await redis.ttl(captcha._keys(43)[0]) <= CHALLENGE_TTL_S
    other = next(e for e in challenge.options if e != challenge.answer)
    assert await captcha.answer(43, challenge.nonce, other) == CaptchaResult.WRONG
    assert await captcha.attempts_left(43) == MAX_FAILS - 1
    new = await captcha.challenge(43)
    assert new is not None and new.nonce != challenge.nonce
    # a tap on the old picture's buttons
    assert await captcha.answer(43, challenge.nonce, challenge.answer) == CaptchaResult.STALE
    assert await captcha.answer(44, new.nonce, new.answer) == CaptchaResult.STALE
    absent = next(e for e in POOL if e not in new.options)
    assert await captcha.answer(43, new.nonce, absent) == CaptchaResult.STALE
    await redis.expire(captcha._keys(43)[0], 0)
    assert await captcha.answer(43, new.nonce, new.answer) == CaptchaResult.STALE
    with pytest.raises(ValidationError):
        await captcha.ensure_passed(43, _ALWAYS)


async def test_two_wrong_answers_lock_for_an_hour(redis: Redis) -> None:
    captcha = TrialCaptcha(redis)
    for index in range(MAX_FAILS):
        challenge = await captcha.challenge(45)
        assert challenge is not None
        assert await captcha.challenge(45) == challenge
        wrong = next(e for e in challenge.options if e != challenge.answer)
        result = await captcha.answer(45, challenge.nonce, wrong)
        assert result == (CaptchaResult.COOLDOWN if index == MAX_FAILS - 1 else CaptchaResult.WRONG)
    assert await captcha.challenge(45) is None
    assert await captcha.attempts_left(45) == 0
    assert 0 < await redis.ttl(captcha._keys(45)[1]) <= COOLDOWN_S
    await redis.expire(captcha._keys(45)[1], 0)
    assert await captcha.challenge(45) is not None


async def test_disabled_never_touches_the_store() -> None:
    redis = AsyncMock(spec=Redis)
    await TrialCaptcha(redis).ensure_passed(46, BotRequirementsDto())
    assert redis.mock_calls == []


async def test_surge_mode_asks_only_during_a_surge(redis: Redis) -> None:
    captcha = TrialCaptcha(redis)
    await captcha.ensure_passed(47, _SURGE)
    await keep_surge_captcha_on(redis)
    with pytest.raises(ValidationError) as error:
        await captcha.ensure_passed(47, _SURGE)
    assert error.value.code == ErrorCode.CAPTCHA_FAILED
    await _pass(captcha, 47)
    await captcha.ensure_passed(47, _SURGE)


@pytest.mark.parametrize("requirements", [_ALWAYS, _SURGE], ids=["always", "surge"])
async def test_store_failure_is_closed(requirements: BotRequirementsDto) -> None:
    redis = AsyncMock(spec=Redis)
    redis.get.side_effect = ConnectionError("down")
    redis.exists.side_effect = ConnectionError("down")
    with pytest.raises(ValidationError) as error:
        await TrialCaptcha(redis).ensure_passed(48, requirements)
    assert error.value.code == ErrorCode.CAPTCHA_FAILED
