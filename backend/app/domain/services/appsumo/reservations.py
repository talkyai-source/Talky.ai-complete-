"""Atomic, weighted holds between deal admission and creation of the calls row."""
from __future__ import annotations

from uuid import UUID

from app.domain.services.minutes_quota import PENDING_RESERVATION_TTL_SECONDS


# Keep the existing pending set so a deployment or plan switch sees older
# attempts too. Store weights separately in the same Redis cluster hash slot.
# Only expired entries are visited. The running sum makes a normal recheck
# independent of how many other calls are pending.
_RESERVE = """
local pending, costs = KEYS[1], KEYS[2]
local member = ARGV[1]
local spent, estimate, budget, ttl = tonumber(ARGV[2]), tonumber(ARGV[3]), tonumber(ARGV[4]), tonumber(ARGV[5])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local total = tonumber(redis.call('HGET', costs, 'total') or '0')
if not total or total < 0 then return -1 end
local expired = redis.call('ZRANGEBYSCORE', pending, '-inf', now)
for _, id in ipairs(expired) do
  local field = ':' .. id
  local held = tonumber(redis.call('HGET', costs, field) or '0')
  if not held or held < 0 or held > total then return -1 end
  total = total - held
  redis.call('HDEL', costs, field)
  redis.call('ZREM', pending, id)
end
local count = redis.call('ZCARD', pending)
local fields = redis.call('HLEN', costs)
if count == 0 and total == 0 and fields <= 1 then
  redis.call('DEL', costs)
elseif fields ~= count + 1 or total < count then
  return -1
else
  redis.call('HSET', costs, 'total', total)
end
local field = ':' .. member
local previous = tonumber(redis.call('HGET', costs, field) or '0')
if not previous or previous < 0 or previous > total then return -1 end
if (previous > 0) ~= (redis.call('ZSCORE', pending, member) ~= false) then return -1 end
local hold = math.max(previous, estimate)
local projected = total - previous + hold
if spent + projected > budget then return 0 end
redis.call('ZADD', pending, now + ttl, member)
redis.call('EXPIRE', pending, ttl + 5)
redis.call('HSET', costs, field, hold, 'total', projected)
redis.call('EXPIRE', costs, ttl + 5)
return 1
"""


async def reserve_deal_minutes(
    redis, tenant_id: str, member: str, *, used: int, reserved_inflight: int, est_minutes: int, allocated: int,
) -> bool:
    """Renew one attempt without shortening its original hold. Refuse unknown outstanding amounts."""
    if (any(type(value) is not int or value < 0 for value in (used, reserved_inflight, est_minutes, allocated))
            or est_minutes == 0 or not member):
        raise ValueError("Invalid reservation")
    key = "minutes:pending:" + str(UUID(tenant_id))
    result = await redis.eval(
        _RESERVE, 2, key, "minutes:weights:{" + key + "}", member,
        used + reserved_inflight, est_minutes, allocated, PENDING_RESERVATION_TTL_SECONDS,
    )
    if type(result) is not int or result not in {0, 1}:
        raise RuntimeError("Cannot confirm pending minutes")
    return result == 1
