"""Calls per minute, hour and day, for a workspace and for its partner.

Counts the outbound ``calls`` rows themselves over rolling windows, so what is
limited is what was really dialled. Test calls and inbound calls do not count.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

from app.core.db_utils import acquire_with_tenant

logger = logging.getLogger(__name__)

# (field on the limits object, window in seconds); partner fields add "aggregate_".
_WINDOWS = (
    ("calls_per_minute", 60),
    ("calls_per_hour", 3600),
    ("calls_per_day", 86400),
)
# Wait suggested when nothing says when a place frees up (a running call).
_DEFAULT_WAIT_SECONDS = 60

# $2 is the call being judged. It already has its row by the time the second
# check runs, and must not count against itself. It may be a calls.id or a
# talklee_call_id, so both are compared as text.
_NOT_THIS_CALL = "($2::text IS NULL OR (id::text <> $2 AND talklee_call_id IS DISTINCT FROM $2))"

# The workspace's own calls, then the same over all workspaces of a partner.
_OWN_COUNT_SQL = f"""
    SELECT COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '60 seconds') AS calls_per_minute,
           COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '3600 seconds') AS calls_per_hour,
           COUNT(*) AS calls_per_day
      FROM calls
     WHERE tenant_id = $1
       AND direction = 'outbound' AND NOT is_test
       AND created_at > NOW() - INTERVAL '86400 seconds'
       AND {_NOT_THIS_CALL}
"""
_PARTNER_COUNT_SQL = f"""
    SELECT COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '60 seconds') AS calls_per_minute,
           COUNT(*) FILTER (WHERE created_at > NOW() - INTERVAL '3600 seconds') AS calls_per_hour,
           COUNT(*) AS calls_per_day
      FROM calls
     WHERE tenant_id = ANY($1::uuid[])
       AND direction = 'outbound' AND NOT is_test
       AND created_at > NOW() - INTERVAL '86400 seconds'
       AND {_NOT_THIS_CALL}
"""

# The limit-th newest call: once it leaves the window one more call fits.
_OWN_WAIT_SQL = f"""
    SELECT EXTRACT(EPOCH FROM (created_at + make_interval(secs => $3) - NOW()))
      FROM calls
     WHERE tenant_id = $1
       AND direction = 'outbound' AND NOT is_test
       AND created_at > NOW() - make_interval(secs => $3)
       AND {_NOT_THIS_CALL}
     ORDER BY created_at DESC
    OFFSET $4 LIMIT 1
"""
_PARTNER_WAIT_SQL = f"""
    SELECT EXTRACT(EPOCH FROM (created_at + make_interval(secs => $3) - NOW()))
      FROM calls
     WHERE tenant_id = ANY($1::uuid[])
       AND direction = 'outbound' AND NOT is_test
       AND created_at > NOW() - make_interval(secs => $3)
       AND {_NOT_THIS_CALL}
     ORDER BY created_at DESC
    OFFSET $4 LIMIT 1
"""

# The same link CallGuard uses: the white-label partner first, else partner_id.
_PARTNER_WORKSPACES_SQL = """
    SELECT t.id
      FROM tenants t
      LEFT JOIN white_label_partners w ON w.id = t.white_label_partner_id
     WHERE COALESCE(w.tenant_id, t.partner_id) = $1
"""


async def _windows_over(
    counts, wait_for, limits: Any, *, prefix: str = "", field: str = ""
) -> List[Dict[str, Any]]:
    over = []
    for name, seconds in _WINDOWS:
        limit = getattr(limits, field + name, None)
        count = counts[name]
        if limit is None or count < limit:
            continue
        wait = await wait_for(seconds, limit - 1) if limit > 0 else None
        wait = seconds if wait is None else max(1, math.ceil(wait))
        over.append({
            "window": prefix + name, "count": count, "limit": limit,
            "retry_after_seconds": wait,
        })
    return over


async def _partner_over(
    pool, partner_id: str, partner_limits: Any, call_id: Optional[str], concurrency_limiter
) -> List[Dict[str, Any]]:
    # A partner's totals span several workspaces, so these reads are platform wide.
    async with acquire_with_tenant(pool, None) as conn:
        tenant_ids = [r["id"] for r in await conn.fetch(_PARTNER_WORKSPACES_SQL, partner_id)]
        if not tenant_ids:
            return []
        over = await _windows_over(
            await conn.fetchrow(_PARTNER_COUNT_SQL, tenant_ids, call_id),
            lambda seconds, skip: conn.fetchval(
                _PARTNER_WAIT_SQL, tenant_ids, call_id, seconds, skip),
            partner_limits, prefix="partner_", field="aggregate_",
        )
        busy = await conn.fetch(
            """
            SELECT DISTINCT tenant_id FROM tenant_telephony_concurrency_leases
             WHERE tenant_id = ANY($1::uuid[]) AND lease_kind = 'call'
               AND state IN ('active', 'releasing', 'expired')
            """,
            tenant_ids,
        )

    # "Active call" is whatever the workspace concurrency check says it is.
    active, limit = 0, partner_limits.aggregate_concurrent_calls
    for row in busy:
        workspace = str(row["tenant_id"])
        async with acquire_with_tenant(pool, workspace) as conn:
            status = await concurrency_limiter.get_status(conn=conn, tenant_id=workspace)
        active += status["active_calls"]
    if active >= limit:
        over.append({
            "window": "partner_concurrent_calls", "count": active, "limit": limit,
            "retry_after_seconds": _DEFAULT_WAIT_SECONDS,
        })
    return over


async def check_volume_limits(
    pool,
    *,
    tenant_id: str,
    tenant_limits: Any,
    partner_id: Optional[str],
    partner_limits: Any,
    call_id: Optional[str],
    concurrency_limiter,
) -> Optional[Dict[str, Any]]:
    """The limit that keeps this call waiting longest, or None if it fits."""
    call_id = str(call_id) if call_id else None
    over: List[Dict[str, Any]] = []
    # A failed count lets the call through, as a failed rate-limit lookup always
    # has: these are volume caps, not consent or money rules.
    try:
        async with acquire_with_tenant(pool, str(tenant_id)) as conn:
            over += await _windows_over(
                await conn.fetchrow(_OWN_COUNT_SQL, str(tenant_id), call_id),
                lambda seconds, skip: conn.fetchval(
                    _OWN_WAIT_SQL, str(tenant_id), call_id, seconds, skip),
                tenant_limits,
            )
    except Exception as exc:  # noqa: BLE001
        logger.warning("call volume limits not checked: %s", type(exc).__name__)
    if partner_id and partner_limits:
        try:
            over += await _partner_over(
                pool, str(partner_id), partner_limits, call_id, concurrency_limiter
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("partner call limits not checked: %s", type(exc).__name__)
    return max(over, key=lambda o: o["retry_after_seconds"]) if over else None
