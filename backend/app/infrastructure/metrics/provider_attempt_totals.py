"""Count accepted provider finishes over the current and preceding nine UTC minute buckets.

The latest observation per credential cannot supply a denominator. These counters
have no tenant, credential, model, request body or provider name. They describe
only the attempts received by the bounded recorder, never all supplier requests.
"""
from __future__ import annotations

import asyncio
import os
import re
import time

MINUTE_US = 60_000_000
WINDOW = 10
COMPONENTS = frozenset({"stt", "llm", "tts", "realtime"})
OUTCOMES = frozenset({"completed", "recognized", "failed", "cancelled", "incomplete", "connected"})
_UNAVAILABLE = {"status": "unavailable", "reason": "no_request_denominator"}
_READ = """
local rows = {}
for _,bucket in ipairs(KEYS) do
  if redis.call('HLEN',bucket) > tonumber(ARGV[1]) then return nil end
  rows[#rows+1] = redis.call('HGETALL',bucket)
end
return rows
"""


def bucket(stamp_us: int) -> str:
    return "talky:{provider-observations}:attempts:v1:" + str(stamp_us // MINUTE_US)


def _summary(totals):
    decided = totals["completed"] + totals["recognized"] + totals["failed"]
    result = {"decided": decided, "failed": totals["failed"], "cancelled": totals["cancelled"],
              "incomplete": totals["incomplete"], "connected": totals["connected"]}
    if decided:
        result["failure_percent"] = round(100 * totals["failed"] / decided, 2)
    return result


def _text(value):
    return value.decode("ascii") if isinstance(value, bytes) else value


async def read_rate(client, *, now_us: int | None = None):
    """Read bounded aggregate evidence. Exclude cancellations, open connections and partial outcomes."""
    try:
        now = now_us if now_us is not None else time.time_ns() // 1000
        slots = [bucket(now - n * MINUTE_US) for n in range(WINDOW)]
        bound = len(COMPONENTS) * len(OUTCOMES)
        rows = await asyncio.wait_for(client.eval(_READ, WINDOW, *slots, bound), timeout=0.25)
        if not isinstance(rows, list) or len(rows) != WINDOW:
            raise ValueError
        by_kind = {}
        total = dict.fromkeys(OUTCOMES, 0)
        for row in rows:
            if not isinstance(row, list) or len(row) > 2 * bound or len(row) % 2:
                raise ValueError
            seen = set()
            for field, value in zip(row[::2], row[1::2], strict=True):
                component, outcome = _text(field).split(":")
                count = _text(value)
                if (component not in COMPONENTS or outcome not in OUTCOMES or (component, outcome) in seen
                        or not isinstance(count, str) or not re.fullmatch(r"[1-9][0-9]{0,11}", count)):
                    raise ValueError
                seen.add((component, outcome))
                by_kind.setdefault(component, dict.fromkeys(OUTCOMES, 0))[outcome] += int(count)
                total[outcome] += int(count)
        result = _summary(total)
        result.update({"status": "observed", "scope": "recorded_terminal_attempts", "minute_buckets": WINDOW,
                       "components": {name: _summary(v) for name, v in sorted(by_kind.items())}})
        if not result["decided"]:
            result.update(_UNAVAILABLE)
        return result
    except Exception:
        return {**_UNAVAILABLE, "reason": "no_request_denominator_read_failed"}


def check_limit(rate):
    """An alert threshold requires an operator-selected percentage and minimum sample."""
    maximum = os.getenv("TALKY_MONITOR_PROVIDER_MAX_FAILURE_PERCENT")
    minimum = os.getenv("TALKY_MONITOR_PROVIDER_MIN_ATTEMPTS")
    if maximum is None and minimum is None:
        return {}
    if not re.fullmatch(r"(?:[1-9][0-9]?|100)", maximum or "") or not re.fullmatch(r"[1-9][0-9]{0,8}", minimum or ""):
        return {"provider_failure_limit": {"status": "unconfigured"}}
    if "components" not in rate:
        return {"provider_failure_limit": {"status": "unavailable"}}
    eligible = {name: item for name, item in rate["components"].items() if item["decided"] >= int(minimum)}
    failed = sorted(name for name, item in eligible.items() if item["failed"] * 100 >= item["decided"] * int(maximum))
    status = "alert" if failed else ("ok" if eligible else "insufficient_sample")
    return {"provider_failure_limit": {"status": status, "components": failed,
                                       "checked": sorted(eligible), "minimum": int(minimum), "percent": int(maximum)}}
