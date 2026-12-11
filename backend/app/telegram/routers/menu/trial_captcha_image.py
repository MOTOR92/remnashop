import colorsys
import io
import math
import random
import tempfile
import time
from functools import cache
from pathlib import Path
from typing import Final, Optional

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from app.core.constants import ASSETS_DIR
from app.modules.subscriptions import CHALLENGE_TTL_S, TrialChallenge

W: Final[int] = 640
H: Final[int] = 360
_EMOJI_DIR: Final[Path] = ASSETS_DIR / "captcha_emoji"
_DECOYS: Final[int] = 2
_JPEG_QUALITY: Final[int] = 82

Color = tuple[int, ...]
Points = list[tuple[float, float]]


@cache
def _emoji(char: str) -> Image.Image:
    with Image.open(_EMOJI_DIR / f"{ord(char):x}.png") as image:
        return image.convert("RGBA")


def _hsv(h: float, s: float, v: float, alpha: Optional[int] = None) -> Color:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, v)
    rgb = (int(r * 255), int(g * 255), int(b * 255))
    return rgb if alpha is None else (*rgb, alpha)


def _wave(rng: random.Random, through: Optional[tuple[float, float]] = None) -> Points:
    y0 = through[1] if through else rng.uniform(0.1 * H, 0.9 * H)
    amp = rng.uniform(0.03, 0.12) * H
    length = rng.uniform(0.35, 0.9) * W
    phase = rng.uniform(0, 2 * math.pi)
    slope = rng.uniform(-0.25, 0.25) * H / W
    x_mid = through[0] if through else W / 2
    return [
        (x, y0 + slope * (x - x_mid) + amp * math.sin(2 * math.pi * x / length + phase))
        for x in range(-8, W + 16, 8)
    ]


def _background(rng: random.Random) -> Image.Image:
    hue = rng.random()
    c1 = _hsv(hue, rng.uniform(0.12, 0.3), rng.uniform(0.55, 0.8))
    c2 = _hsv(hue + rng.uniform(0.25, 0.6), rng.uniform(0.12, 0.3), rng.uniform(0.7, 0.92))
    side = int(math.hypot(W, H)) + 2
    grad = Image.linear_gradient("L").resize((side, side)).rotate(rng.uniform(0, 360))
    left, top = (side - W) // 2, (side - H) // 2
    image = ImageOps.colorize(grad.crop((left, top, left + W, top + H)), c1, c2).convert("RGBA")
    draw = ImageDraw.Draw(image, "RGBA")
    for _ in range(rng.randint(160, 260)):
        r, x, y = rng.randint(1, 4), rng.randrange(W), rng.randrange(H)
        draw.ellipse(
            (x - r, y - r, x + r, y + r), fill=_hsv(rng.random(), 0.5, 0.9, rng.randint(60, 140))
        )
    for _ in range(rng.randint(4, 7)):
        draw.line(
            _wave(rng),
            fill=_hsv(rng.random(), 0.6, 0.85, rng.randint(90, 160)),
            width=rng.randint(2, 4),
            joint="curve",
        )
    return image


def _recolor(glyph: Image.Image, rng: random.Random) -> Image.Image:
    # keeps light and shade, drops the colors a script would match on
    hue = rng.random()
    shade = ImageOps.autocontrast(glyph.convert("L"))
    dark, light = _hsv(hue, 0.7, 0.25), _hsv(hue + rng.uniform(0.1, 0.4), 0.5, 0.98)
    out = ImageOps.colorize(shade, dark, light).convert("RGBA")
    out.putalpha(glyph.getchannel("A"))
    return out


def _perspective(glyph: Image.Image, rng: random.Random, k: float = 0.18) -> Image.Image:
    w, h = glyph.size

    def j() -> float:
        return rng.uniform(-k, k)

    quad = (j() * w, j() * h, j() * w, h + j() * h, w + j() * w, h + j() * h, w + j() * w, j() * h)
    return glyph.transform(glyph.size, Image.Transform.QUAD, quad, Image.Resampling.BICUBIC)


def _bend(glyph: Image.Image, rng: random.Random) -> Image.Image:
    w, h = glyph.size
    amp, period, phase = rng.uniform(0.03, 0.06) * w, rng.uniform(0.6, 1.2) * h, rng.uniform(0, 6.3)

    def dx(y: int) -> float:
        return amp * math.sin(2 * math.pi * y / period + phase)

    step = 6
    mesh = [
        (
            (0, y, w, y + step),
            (dx(y), y, dx(y + step), y + step, w + dx(y + step), y + step, w + dx(y), y),
        )
        for y in range(0, h, step)
    ]
    return glyph.transform(glyph.size, Image.Transform.MESH, mesh, Image.Resampling.BICUBIC)


def _shift_bands(glyph: Image.Image, rng: random.Random) -> Image.Image:
    w, h = glyph.size
    out = glyph.copy()
    for _ in range(rng.randint(2, 3)):
        y, band_h = (
            rng.randint(int(0.15 * h), int(0.85 * h)),
            rng.randint(int(0.04 * h), int(0.09 * h)),
        )
        band = glyph.crop((0, y, w, y + band_h))
        dx = rng.choice((-1, 1)) * rng.randint(int(0.02 * w), int(0.04 * w))
        out.paste((0, 0, 0, 0), (0, y, w, y + band_h))
        out.alpha_composite(band, (max(dx, 0), y), (max(-dx, 0), 0))
    return out


def _distort(char: str, size: int, rng: random.Random) -> Image.Image:
    glyph = _emoji(char)
    scale = size / max(glyph.size)
    glyph = glyph.resize(
        (
            int(glyph.width * scale * rng.uniform(0.85, 1.15)),
            int(glyph.height * scale * rng.uniform(0.85, 1.15)),
        ),
        Image.Resampling.LANCZOS,
    )
    pad = Image.new("RGBA", (int(glyph.width * 1.4), int(glyph.height * 1.4)))
    pad.alpha_composite(glyph, ((pad.width - glyph.width) // 2, (pad.height - glyph.height) // 2))
    out = _shift_bands(_bend(_perspective(_recolor(pad, rng), rng), rng), rng)
    out = out.rotate(rng.uniform(-25, 25), expand=True, resample=Image.Resampling.BICUBIC)
    return out.crop(out.getbbox())


def render(ch: TrialChallenge) -> bytes:
    """JPEG with ch.answer as the largest emoji; the same nonce draws the same picture."""
    rng = random.Random(int(ch.nonce, 16))
    image = _background(rng)

    # faint, small and blurred: a script looking for any option finds more than one
    for char in rng.sample([o for o in ch.options if o != ch.answer], _DECOYS):
        decoy = _distort(char, int(rng.uniform(0.14, 0.19) * H), rng).filter(
            ImageFilter.GaussianBlur(1.5)
        )
        alpha = rng.uniform(0.35, 0.55)
        decoy.putalpha(decoy.getchannel("A").point(lambda a, k=alpha: int(a * k)))
        image.alpha_composite(
            decoy,
            (rng.randint(0, max(W - decoy.width, 0)), rng.randint(0, max(H - decoy.height, 0))),
        )

    glyph = _distort(ch.answer, int(rng.uniform(0.55, 0.65) * H), rng)
    if glyph.width > W - 10 or glyph.height > H - 10:
        fit = min((W - 10) / glyph.width, (H - 10) / glyph.height)
        glyph = glyph.resize(
            (int(glyph.width * fit), int(glyph.height * fit)), Image.Resampling.LANCZOS
        )
    x, y = rng.randint(5, W - glyph.width - 5), rng.randint(5, H - glyph.height - 5)
    image.alpha_composite(glyph, (x, y))

    draw = ImageDraw.Draw(image, "RGBA")
    for _ in range(rng.randint(3, 4)):
        draw.line(
            _wave(rng, through=(x + glyph.width / 2, y + glyph.height * rng.uniform(0.2, 0.8))),
            fill=_hsv(rng.random(), 0.5, 0.95, rng.randint(150, 210)),
            width=rng.randint(1, 2),
        )

    out = io.BytesIO()
    image.convert("RGB").save(out, "JPEG", quality=_JPEG_QUALITY)
    return out.getvalue()


def image_path(ch: TrialChallenge) -> str:
    directory = Path(tempfile.gettempdir()) / "remnashop-trial-captcha"
    directory.mkdir(mode=0o700, exist_ok=True)
    cutoff = time.time() - 2 * CHALLENGE_TTL_S
    for old in directory.glob("*.jpg"):
        try:
            if old.stat().st_mtime < cutoff:
                old.unlink(missing_ok=True)
        except OSError:
            pass
    path = directory / f"{ch.nonce}.jpg"
    if not path.exists():
        with tempfile.NamedTemporaryFile(dir=directory, delete=False) as tmp:
            tmp.write(render(ch))
            name = tmp.name
        Path(name).replace(path)
    return str(path)
