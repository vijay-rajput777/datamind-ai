"""Redis client factory and a fixed-window rate limiter."""

from dataclasses import dataclass

from redis.asyncio import Redis

from app.core.config import Settings


def create_redis(settings: Settings) -> Redis:
    return Redis.from_url(settings.redis_url, decode_responses=True, socket_timeout=2, socket_connect_timeout=2)


@dataclass(frozen=True)
class LimitResult:
    allowed: bool
    remaining: int
    retry_after: int  # seconds until the window resets


class FixedWindowLimiter:
    def __init__(self, redis: Redis) -> None:
        self._redis = redis

    async def hit(self, key: str, limit: int, window_seconds: int) -> LimitResult:
        redis_key = f"rl:{key}"
        async with self._redis.pipeline(transaction=True) as pipe:
            pipe.incr(redis_key)
            pipe.ttl(redis_key)
            count, ttl = await pipe.execute()
        if ttl < 0:  # first hit, or a key that lost its expiry
            await self._redis.expire(redis_key, window_seconds)
            ttl = window_seconds
        return LimitResult(allowed=count <= limit, remaining=max(limit - count, 0), retry_after=ttl)
