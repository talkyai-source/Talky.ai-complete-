"""Build an authorized billing view from the same ledger and allowance window as the dialer."""
from __future__ import annotations

from uuid import UUID

from app.domain.services.minutes_quota import MeteringUnavailable, compute_minutes_status
from app.domain.services.payg import PAYG_PLAN_ID
from app.domain.services.topup_usage import topup_minutes_left

from . import PAUSED_PLAN, PLAN_PREFIX, is_grant_plan
from .licenses import DealError, fingerprint, read_grant


async def fresh_session(conn, session_id: UUID | None, user_id: UUID) -> bool:
    """Hold a fresh interactive session until the transaction ends."""
    if not session_id:
        return False
    row = await conn.fetchval(
        """SELECT true FROM security_sessions
           WHERE id=$1 AND user_id=$2 AND revoked=false AND expires_at>clock_timestamp()
             AND created_at>=clock_timestamp()-interval '10 minutes' AND created_at<=clock_timestamp()
             AND NOT COALESCE(requires_verification,false) FOR SHARE""", session_id, user_id)
    return bool(row)


async def _pending(conn, ticket, tenant_id):
    if not ticket:
        return None
    pending = await conn.fetchrow(
        "SELECT * FROM public.appsumo_preview_claim($1,$2)", fingerprint(ticket), tenant_id)
    if not pending:
        raise DealError("invalid_ticket")
    if not pending["permitted"]:
        raise DealError("already_bound")
    row = await conn.fetchrow(
        """SELECT version,partner_plan_name,tier,minutes,agents,users,campaigns,concurrent_calls,allow_topups
             FROM public.appsumo_read_terms($1)""", pending["version"])
    if not row:
        raise DealError("deal_unavailable")
    return {**dict(row), "expires_at": pending["expires_at"]}


async def _prepaid_resumed(conn, tenant_id) -> bool:
    """The owner's saved choice after the latest license ended, so a reload cannot lose it."""
    return bool(await conn.fetchval(
        """SELECT paid_resumed_at IS NOT NULL FROM appsumo_licenses
           WHERE tenant_id=$1 AND state='deactivated' ORDER BY bound_at DESC,id DESC LIMIT 1""", tenant_id))


async def allowance_snapshot(conn, tenant_id: UUID):
    tid = str(tenant_id)
    status = (await compute_minutes_status(conn, tid)).require_available()
    if status.unlimited:
        raise MeteringUnavailable("unexpected_allowance")
    purchased = await topup_minutes_left(conn, tid, status.used_minutes)
    return {
        "remaining_minutes": status.remaining_minutes, "used_minutes": status.used_minutes,
        "purchased_minutes_left": purchased,
        "included_minutes_left": max(0, status.remaining_minutes - purchased),
    }


# Each count repeats appsumo_enforce_limits (migration 0111), so "2 of 2" means the next is refused.
_COUNTS = """
    SELECT
      (SELECT count(*) FROM tenant_users WHERE tenant_id=$1 AND status IN ('active','pending')) AS users,
      (SELECT count(*) FROM campaigns WHERE tenant_id=$1 AND status IN ('running','scheduled')) AS agents,
      (SELECT count(*) FROM campaigns WHERE tenant_id=$1 AND status <> 'deleted') AS campaigns
"""
# Kept apart so the tenant predicate on calls can be checked on its own.
_LIVE_CALLS = """
    SELECT count(*) FROM calls WHERE tenant_id=$1 AND is_test IS NOT TRUE
      AND ((status <> ALL(ARRAY['ended','completed','failed','cancelled','canceled',
                                'rejected','busy','no_answer'])
            AND ended_at IS NULL AND duration_seconds IS NULL)
           OR (direction='inbound' AND billing_status IN ('reserved','held')))
"""


async def account_view(conn, tenant_id: UUID, *, ticket: str | None = None):
    """Read no partner identity, ticket value, license number or cross-tenant account into a response."""
    # Add each elapsed month count to the original anchor, never to a shortened February.
    tenant = await conn.fetchrow(
        """WITH target AS (
               SELECT business_name,plan_id,minutes_allocated,allowance_anchor_at AS anchor,
                 ((extract(year FROM now())-extract(year FROM allowance_anchor_at))*12
                   +extract(month FROM now())-extract(month FROM allowance_anchor_at))::int AS elapsed
                 FROM tenants WHERE id=$1 FOR SHARE
           ), current_month AS (
               SELECT *,elapsed - (anchor+make_interval(months=>elapsed)>now())::int AS period
                 FROM target
           )
           SELECT business_name,plan_id,minutes_allocated,
                  anchor+make_interval(months=>period) AS window_start,
                  anchor+make_interval(months=>period+1) AS renews_at
             FROM current_month""", tenant_id)
    if not tenant:
        raise DealError("account_unavailable")
    plan = tenant["plan_id"]
    active = is_grant_plan(plan)
    paused = plan == PAUSED_PLAN
    pending, problem = None, None
    try:
        pending = await _pending(conn, ticket, tenant_id)
    except DealError as exc:
        if str(exc) not in {"invalid_ticket", "already_bound"}:
            raise
        problem = str(exc)
    current = await read_grant(conn, tenant_id) if active else None
    if active and (not current or PLAN_PREFIX + current["version"] != plan
                   or current["minutes"] != tenant["minutes_allocated"] or not tenant["renews_at"]):
        raise DealError("deal_unavailable")
    usage = await allowance_snapshot(conn, tenant_id) if active or paused else None
    counts = ({**dict(await conn.fetchrow(_COUNTS, tenant_id)), "calls": await conn.fetchval(_LIVE_CALLS, tenant_id)}
              if active else None)
    return {
        "counts": counts,
        "tenant_id": str(tenant_id), "workspace": tenant["business_name"],
        "status": "active" if active else "paused" if paused else "none",
        "prepaid_resumed": plan == PAYG_PLAN_ID and await _prepaid_resumed(conn, tenant_id),
        "current": current, "pending": pending, "pending_problem": problem, "usage": usage,
        "window_start": tenant["window_start"] if active else None,
        "renews_at": tenant["renews_at"] if active else None,
    }
