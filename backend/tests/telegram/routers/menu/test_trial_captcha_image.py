import io

import pytest
from PIL import Image

from app.modules.subscriptions.trial_captcha import POOL, TrialChallenge
from app.telegram.routers.menu.trial_captcha_image import H, W, render


@pytest.mark.parametrize("emoji", POOL)
def test_every_pool_emoji_renders(emoji: str) -> None:
    options = (emoji, *[e for e in POOL if e != emoji][:7])
    challenge = TrialChallenge(nonce="1234567890abcdef", answer=emoji, options=options)
    with Image.open(io.BytesIO(render(challenge))) as image:
        assert image.size == (W, H)
        assert image.format == "JPEG"


def test_same_nonce_same_picture() -> None:
    challenge = TrialChallenge.new()
    assert render(challenge) == render(challenge)
