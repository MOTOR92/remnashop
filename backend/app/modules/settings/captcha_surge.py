from typing import Final

from redis.asyncio import Redis

from app.core.constants import REDIS_KEY_PREFIX, TIME_1H

# key kept from the cabinet-only version, so a surge in progress survives the upgrade
_SURGE_KEY: Final[str] = f"{REDIS_KEY_PREFIX}cabinet:captcha_surge"


async def keep_surge_captcha_on(redis: Redis) -> None:
    # renewed every minute the surge lasts, off an hour after it ends
    await redis.set(_SURGE_KEY, 1, ex=TIME_1H)


async def surge_captcha_on(redis: Redis) -> bool:
    return bool(await redis.exists(_SURGE_KEY))
