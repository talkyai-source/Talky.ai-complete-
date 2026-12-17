"""Reserve a public demo start across replicas in one Redis operation."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from uuid import uuid4

logger = logging.getLogger(__name__)

# Redis time makes window boundaries independent of application clock drift.
# Both sorted sets use the same hash slot. Only successful starts consume space.
_RESERVE = """
local stamp = redis.call('TIME')
local now = tonumber(stamp[1]) * 1000000 + tonumber(stamp[2])
local day = now - 86400000000
local hour = now - 3600000000
redis.call('ZREMRANGEBYSCORE', KEYS[1], '-inf', day)
redis.call('ZREMRANGEBYSCORE', KEYS[2], '-inf', day)
local count = redis.call('ZCARD', KEYS[1])
if count >= tonumber(ARGV[1]) then return -1 end
if redis.call('ZCARD', KEYS[2]) >= tonumber(ARGV[2]) then return -2 end
local after = '(' .. string.format('%.0f', hour)
if redis.call('ZCOUNT', KEYS[2], after, '+inf') >= tonumber(ARGV[3]) then return -3 end
for i = 1, 2 do
    redis.call('ZADD', KEYS[i], now, ARGV[4])
    redis.call('EXPIRE', KEYS[i], 86401)
end
return count + 1
"""


async def reserve_start(client, visitor: str, site_daily: int, visitor_daily: int,
                        visitor_hourly: int) -> str | None:
    digest = hashlib.sha256(visitor.encode()).hexdigest()
    try:
        async with asyncio.timeout(1):
            result = await client.eval(
                _RESERVE, 2, "demo:{starts}:all", "demo:{starts}:" + digest,
                site_daily, visitor_daily, visitor_hourly, uuid4().hex,
            )
    except Exception as exc:
        logger.warning("Shared demo budget unavailable: %s", type(exc).__name__)
        return "unavailable"
    if type(result) is not int or result <= 0:
        return {-1: "site_daily", -2: "visitor_daily", -3: "visitor_hourly"}.get(
            result, "unavailable"
        ) if type(result) is int else "unavailable"
    if result == int(site_daily * 0.8):
        logger.warning("Ask AI site start budget 80%% used: %d of %d in the last 24 h",
                       result, site_daily)
    return None
