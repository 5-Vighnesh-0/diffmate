"""Fixed-window rate limit per client IP and minute, counted in Redis (shared by all workers)."""

import logging
import time

from fastapi import Depends, HTTPException, Request

from app.api.deps import get_redis
from app.core.config import get_settings

log = logging.getLogger(__name__)
now = time.time  # replaced in tests to keep the window fixed


def client_ip(request: Request) -> str:
    # Trusted only because the edge in front sets it: Cloudflare overwrites cf-connecting-ip
    # (tunnel, Render), Vercel overwrites x-real-ip; locally only 127.0.0.1 reaches the API.
    header = get_settings().client_ip_header
    forwarded = request.headers.get(header, "") if header else ""
    return forwarded.strip()[:64] or (request.client.host if request.client else "unknown")


def rate_limit(bucket: str, per_minute: int):
    async def check(request: Request, redis=Depends(get_redis)) -> None:
        t = now()
        key = f"rl:{bucket}:{client_ip(request)}:{int(t // 60)}"
        try:
            await redis.set(key, 0, nx=True, ex=120)  # TTL exists before the first increment
            count = await redis.incr(key)
        except Exception as e:
            # Fail closed: no unlimited requests while Redis is down. Only the error's type is
            # logged; its text can hold the Redis URL with its password.
            log.error("rate limit unavailable (%s): Redis error", type(e).__name__)
            raise HTTPException(503, "Try again later") from None
        if count > per_minute:
            retry_after = str(int(60 - t % 60) + 1)
            raise HTTPException(429, "Too many requests", headers={"Retry-After": retry_after})

    return check
