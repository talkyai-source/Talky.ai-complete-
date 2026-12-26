"""Optional alerts on aggregate call outcomes and estimated variable cost.

One indexed, bounded query. Only final non-test calls created over the last
24 hours count. This independent operational estimate never prices a call
for billing or consumes statement data.
"""
from __future__ import annotations

import asyncio
import os
import re
from decimal import Decimal, localcontext

from app.core.db_utils import acquire_with_tenant
from app.domain.services.call_status import TERMINAL_CALL_STATUSES

_MAX_ROWS = 100_000
_SETTINGS = {
    "session_failures": ("CALL_FAILURE_PERCENT", "MIN_FINISHED_CALLS"),
    "call_usage": ("CALL_MINUTES_24H",),
    "estimated_spend": ("COST_USD_24H", "COST_USD_PER_MINUTE"),
}
_SQL = """
    WITH recent AS (
        SELECT status, duration_seconds, answered_at, processing_status
          FROM calls
         WHERE created_at>=now()-interval '24 hours' AND created_at<=now() AND is_test IS FALSE
         LIMIT $1
    )
    SELECT count(*) AS sampled,
           count(*) FILTER (WHERE status=ANY($2::text[])) AS finished,
           count(*) FILTER (WHERE status=ANY($2::text[])
              AND (status='failed' OR processing_status='failed')) AS failed,
           COALESCE(sum(duration_seconds) FILTER
              (WHERE status=ANY($2::text[]) AND duration_seconds>=0),0) AS seconds,
           count(*) FILTER (WHERE status=ANY($2::text[]) AND
              (duration_seconds<0 OR (duration_seconds IS NULL
                  AND (answered_at IS NOT NULL OR status IN ('completed','ended'))))) AS missing_duration
      FROM recent
"""


def _limits():
    result, configured = {}, {}
    for name, fields in _SETTINGS.items():
        raw = [os.getenv("TALKY_MONITOR_" + field) for field in fields]
        if all(value is None for value in raw):
            continue
        result[name] = {"status": "unconfigured"}
        if name == "estimated_spend":
            if any(not re.fullmatch(r"(0|[1-9][0-9]{0,9})([.][0-9]{1,9})?", value or "") for value in raw):
                continue
            values = [Decimal(value) for value in raw]
            if min(values) <= 0:
                continue
        else:
            if any(not re.fullmatch(r"[1-9][0-9]{0,8}", value or "") for value in raw):
                continue
            values = [int(value) for value in raw]
            if name == "session_failures" and (values[0] > 100 or values[1] > _MAX_ROWS):
                continue
        configured[name] = values
        result[name] = {"status": "unavailable"}
    return result, configured


def _evaluate(row, limits):
    sampled, finished, failed, seconds, missing = (
        row[key] for key in ("sampled", "finished", "failed", "seconds", "missing_duration"))
    if (not all(type(v) is int for v in (sampled, finished, failed, seconds, missing))
            or not 0 <= failed <= finished <= sampled <= _MAX_ROWS or not 0 <= missing <= finished or seconds < 0):
        raise ValueError("Unconfirmed call totals")
    common = {"scope": "non_test_calls_created_24h", "finished": finished}
    result = {}
    if "session_failures" in limits:
        maximum, minimum = limits["session_failures"]
        status = "insufficient_sample" if finished < minimum else "alert" if failed * 100 >= finished * maximum else "ok"
        result["session_failures"] = {**common, "status": status, "failed": failed}
    usage = {**common, "recorded_seconds": seconds, "missing_duration": missing}
    fallback = "unavailable" if missing else "ok"
    if "call_usage" in limits:
        passed = seconds >= limits["call_usage"][0] * 60
        result["call_usage"] = {**usage, "status": "alert" if passed else fallback}
    if "estimated_spend" in limits:
        budget, unit = limits["estimated_spend"]
        with localcontext() as ctx:
            ctx.prec = 60
            cost = seconds * unit
            result["estimated_spend"] = {
                **usage, "status": "alert" if cost >= budget * 60 else fallback,
                "estimated_variable_usd": format(cost / 60, ".9f"),
            }
    return result


async def check_call_budgets(pool) -> dict:
    result, active = _limits()
    if not active:
        return result
    try:
        async with asyncio.timeout(2):
            async with acquire_with_tenant(pool, None, timeout=1) as conn:
                row = await conn.fetchrow(_SQL, _MAX_ROWS + 1, list(TERMINAL_CALL_STATUSES))
            result.update(_evaluate(row, active))
    except Exception:
        # Configured checks remain unavailable. No identifiers or database errors leave this monitor.
        pass
    return result
