import colorsys
import io
import math
import random
import tempfile
import time
from pathlib import Path
from typing import Final, Optional

from PIL import Image, ImageDraw, ImageOps

from app.modules.subscriptions import CHALLENGE_TTL_S, TrialChallenge

W: Final[int] = 640
H: Final[int] = 360
SS: Final[int] = 2


def _unit_points(shape: str) -> list[tuple[float, float]]:
    """Контур фигуры в единицах радиуса, ось y — вверх, центр масс около нуля."""
    tau = 2 * math.pi
    if shape == "circle":
        return [(0.9 * math.cos(tau * k / 72), 0.9 * math.sin(tau * k / 72)) for k in range(72)]
    if shape == "square":
        return [(-0.78, -0.78), (0.78, -0.78), (0.78, 0.78), (-0.78, 0.78)]
    if shape == "triangle":
        return [
            (
                1.1 * math.cos(math.radians(90 + 120 * k)),
                1.1 * math.sin(math.radians(90 + 120 * k)) - 0.2,
            )
            for k in range(3)
        ]
    if shape == "star":
        return [
            (
                (1.05 if k % 2 == 0 else 0.45) * math.cos(math.radians(90 + 36 * k)),
                (1.05 if k % 2 == 0 else 0.45) * math.sin(math.radians(90 + 36 * k)) - 0.05,
            )
            for k in range(10)
        ]
    if shape == "heart":
        pts = []
        for k in range(90):
            t = tau * k / 90
            x = 16 * math.sin(t) ** 3
            y = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
            pts.append((x / 16.5, y / 16.5 + 0.12))
        return pts
    if shape == "cross":
        a = 0.32
        return [
            (-a, 0.95),
            (a, 0.95),
            (a, a),
            (0.95, a),
            (0.95, -a),
            (a, -a),
            (a, -0.95),
            (-a, -0.95),
            (-a, -a),
            (-0.95, -a),
            (-0.95, a),
            (-a, a),
        ]
    if shape == "moon":
        d, r = 0.5, 0.85
        x0 = (1 - r * r + d * d) / (2 * d)
        y0 = math.sqrt(1 - x0 * x0)
        a0 = math.atan2(y0, x0)
        b0 = math.atan2(y0, x0 - d)
        outer = [
            (math.cos(a0 + (tau - 2 * a0) * k / 48), math.sin(a0 + (tau - 2 * a0) * k / 48))
            for k in range(49)
        ]
        inner = [
            (
                d + r * math.cos(-b0 - (tau - 2 * b0) * k / 40 + tau),
                r * math.sin(-b0 - (tau - 2 * b0) * k / 40 + tau),
            )
            for k in range(41)
        ]
        return [(x + 0.3, y) for x, y in outer + inner]
    if shape == "arrow":
        return [
            (0, 1.0),
            (0.8, 0.1),
            (0.28, 0.1),
            (0.28, -1.0),
            (-0.28, -1.0),
            (-0.28, 0.1),
            (-0.8, 0.1),
        ]
    raise ValueError(shape)


def _place(
    points: list[tuple[float, float]], cx: float, cy: float, radius: float, angle_deg: float
) -> list[tuple[float, float]]:
    a = math.radians(angle_deg)
    ca, sa = math.cos(a), math.sin(a)
    return [(cx + radius * (x * ca - y * sa), cy - radius * (x * sa + y * ca)) for x, y in points]


def _hsv(h: float, s: float, v: float, alpha: Optional[int] = None) -> tuple[int, ...]:
    r, g, b = colorsys.hsv_to_rgb(h % 1.0, s, v)
    rgb = (int(r * 255), int(g * 255), int(b * 255))
    return rgb if alpha is None else (*rgb, alpha)


def _wave(
    rng: random.Random, w: int, h: int, through: Optional[tuple[float, float]] = None
) -> list[tuple[float, float]]:
    y0 = through[1] if through else rng.uniform(0.1 * h, 0.9 * h)
    amp = rng.uniform(0.03, 0.12) * h
    length = rng.uniform(0.35, 0.9) * w
    phase = rng.uniform(0, 2 * math.pi)
    slope = rng.uniform(-0.25, 0.25) * h / w
    x_mid = through[0] if through else w / 2
    step = max(8, w // 80)
    return [
        (x, y0 + slope * (x - x_mid) + amp * math.sin(2 * math.pi * x / length + phase))
        for x in range(-step, w + 2 * step, step)
    ]


def _layout(
    rng: random.Random, shape: str, w: int, h: int
) -> tuple[list[tuple[float, float]], tuple[float, float], float]:
    """Где и как лежит фигура: (контур, центр, радиус). Поворот небольшой, чтобы
    квадрат не стал ромбом, а стрелка — стрелкой; центр выбирается по настоящим
    габаритам повёрнутой фигуры (с тенью и контуром), так что она целиком в кадре."""
    radius = rng.uniform(0.27, 0.33) * h
    angle = rng.uniform(-35, 35) if shape == "moon" else rng.uniform(-15, 15)
    probe = _place(_unit_points(shape), 0, 0, radius, angle)
    min_x, max_x = min(x for x, _ in probe), max(x for x, _ in probe)
    min_y, max_y = min(y for _, y in probe), max(y for _, y in probe)
    margin = 0.05 * h  # контур, тень и воздух до края
    cx = rng.uniform(margin - min_x, w - margin - max_x)
    cy = rng.uniform(margin - min_y, h - margin - max_y)
    return [(x + cx, y + cy) for x, y in probe], (cx, cy), radius


def render(ch: TrialChallenge) -> bytes:
    """JPEG с фигурой ch.answer. Одинаковый seed — одинаковая картинка."""
    rng = random.Random(int(ch.nonce, 16))
    w, h = W * SS, H * SS

    hue = rng.random()
    c1 = _hsv(hue, rng.uniform(0.12, 0.3), rng.uniform(0.55, 0.8))
    c2 = _hsv(hue + rng.uniform(0.25, 0.6), rng.uniform(0.12, 0.3), rng.uniform(0.7, 0.92))
    side = int(math.hypot(w, h)) + 2
    grad = Image.linear_gradient("L").resize((side, side)).rotate(rng.uniform(0, 360))
    left, top = (side - w) // 2, (side - h) // 2
    grad = grad.crop((left, top, left + w, top + h))
    img = ImageOps.colorize(grad, c1, c2).convert("RGB")
    draw = ImageDraw.Draw(img, "RGBA")

    for _ in range(rng.randint(160, 260)):
        rad = rng.randint(2, 7) * SS
        x, y = rng.randrange(w), rng.randrange(h)
        draw.ellipse(
            (x - rad, y - rad, x + rad, y + rad),
            fill=_hsv(rng.random(), 0.5, 0.9, rng.randint(60, 140)),
        )
    for _ in range(rng.randint(4, 7)):
        draw.line(
            _wave(rng, w, h),
            fill=_hsv(rng.random(), 0.6, 0.85, rng.randint(90, 160)),
            width=rng.randint(3, 7) * SS,
            joint="curve",
        )

    pts, (cx, cy), radius = _layout(rng, ch.answer, w, h)
    draw.polygon([(x + 7 * SS, y + 9 * SS) for x, y in pts], fill=(0, 0, 0, 70))
    draw.polygon(
        pts,
        fill=_hsv(rng.random(), rng.uniform(0.75, 1.0), rng.uniform(0.85, 1.0), 255),
        outline=(25, 22, 35, 255),
        width=5 * SS,
    )

    for _ in range(rng.randint(2, 3)):
        draw.line(
            _wave(rng, w, h, through=(cx, cy + rng.uniform(-0.5, 0.5) * radius)),
            fill=_hsv(rng.random(), 0.4, 0.95, rng.randint(110, 170)),
            width=2 * SS,
        )

    out = io.BytesIO()
    img.resize((W, H), Image.Resampling.LANCZOS).save(out, "JPEG", quality=82)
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
