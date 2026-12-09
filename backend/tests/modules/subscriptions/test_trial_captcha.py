import asyncio
import io
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from redis.asyncio import Redis
from redis.exceptions import ConnectionError

from app.core.error_codes import ErrorCode
from app.core.exceptions import ValidationError
from app.modules.subscriptions.trial_captcha import (
    CHALLENGE_TTL_S,
    COOLDOWN_S,
    PASS_TTL_S,
    SHAPES,
    CaptchaResult,
    TrialCaptcha,
    TrialChallenge,
)
from app.telegram.routers.menu.trial_captcha_image import render


async def test_correct_and_duplicate(redis: Redis) -> None:
    captcha = TrialCaptcha(redis)
    challenge = await captcha.challenge(41)
    assert challenge is not None
    assert len(set(challenge.options)) == 6
    results = await asyncio.gather(
        captcha.answer(41, challenge.nonce, challenge.answer),
        captcha.answer(41, challenge.nonce, challenge.answer),
    )
    assert sorted(results) == [CaptchaResult.PASSED, CaptchaResult.STALE]
    await captcha.require_pass(41)
    assert 0 < await redis.ttl(captcha._keys(41)[2]) <= PASS_TTL_S
    with pytest.raises(ValidationError):
        await captcha.require_pass(42)


async def test_wrong_and_expired(redis: Redis) -> None:
    captcha = TrialCaptcha(redis)
    challenge = await captcha.challenge(43)
    assert challenge is not None
    assert 0 < await redis.ttl(captcha._keys(43)[0]) <= CHALLENGE_TTL_S
    other = next(s for s in challenge.options if s != challenge.answer)
    assert await captcha.answer(43, challenge.nonce, other) == CaptchaResult.WRONG
    assert not await captcha.passed(43)
    new = await captcha.challenge(43)
    assert new is not None and new.nonce != challenge.nonce
    assert await captcha.answer(43, challenge.nonce, challenge.answer) == CaptchaResult.STALE
    assert await captcha.answer(44, new.nonce, new.answer) == CaptchaResult.STALE
    await redis.expire(captcha._keys(43)[0], 0)
    assert await captcha.answer(43, new.nonce, new.answer) == CaptchaResult.STALE
    assert await redis.get(captcha._keys(43)[1]) == "1"
    with pytest.raises(ValidationError):
        await captcha.require_pass(43)


async def test_three_wrong_answers_and_back(redis: Redis) -> None:
    captcha = TrialCaptcha(redis)
    for index in range(3):
        challenge = await captcha.challenge(45)
        assert challenge is not None
        assert await captcha.challenge(45) == challenge
        wrong = next(s for s in challenge.options if s != challenge.answer)
        result = await captcha.answer(45, challenge.nonce, wrong)
        assert result == (CaptchaResult.COOLDOWN if index == 2 else CaptchaResult.WRONG)
    assert await captcha.challenge(45) is None
    assert 0 < await captcha.cooldown(45) <= COOLDOWN_S
    assert not await captcha.passed(45)
    await redis.expire(captcha._keys(45)[1], 0)
    assert await captcha.challenge(45) is not None


async def test_store_failure_is_closed() -> None:
    redis = AsyncMock(spec=Redis)
    redis.get.side_effect = ConnectionError("down")
    with pytest.raises(ValidationError) as error:
        await TrialCaptcha(redis).require_pass(46)
    assert error.value.code == ErrorCode.CAPTCHA_FAILED


@pytest.mark.parametrize("shape", SHAPES)
def test_shape_renders(shape: str) -> None:
    ch = TrialChallenge("1234567890abcdef", shape, (shape,))
    with Image.open(io.BytesIO(render(ch))) as image:
        assert image.size == (640, 360)
        assert image.format == "JPEG"
