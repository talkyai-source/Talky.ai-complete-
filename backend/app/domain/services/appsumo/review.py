"""Read-only, one-workspace evidence for a freshly authorized platform operator."""
from __future__ import annotations

from decimal import Decimal
from uuid import UUID

from .account import account_view
from .licenses import DealError

PAGE_SIZE = 25


def _money(value: Decimal | None) -> str | None:
    return format(value, "f") if value is not None and value.is_finite() else None


async def review_workspace(conn, tenant_id: UUID, offset: int = 0) -> dict:
    """Keep partner history, minute movements and observed cost events distinct."""
    if type(offset) is not int or not 0 <= offset <= 10_000:
        raise DealError("invalid_offset")
    view = await account_view(conn, tenant_id)
    license_row = await conn.fetchrow(
        """SELECT l.state,l.purchased_at,l.bound_at,l.paid_resumed_at,d.version,d.tier,d.partner_plan_name
             FROM appsumo_licenses l JOIN LATERAL public.appsumo_read_terms(l.version) d ON true
            WHERE l.tenant_id=$1
            ORDER BY (l.state='active') DESC,l.bound_at DESC,l.updated_at DESC,l.id DESC LIMIT 1""", tenant_id)
    report = {
        "tenant_id": view["tenant_id"], "workspace": view["workspace"], "status": view["status"],
        "license": dict(license_row) if license_row else None,
        "current": view["current"], "usage": view["usage"],
        "window_start": view["window_start"], "renews_at": view["renews_at"],
        "movements": [], "history": [], "next_offset": None, "costs": None,
    }
    if not license_row:
        return report
    history = await conn.fetch(
        "SELECT * FROM public.appsumo_history($1,$2,$3)", tenant_id, PAGE_SIZE + 1, offset)
    report["history"] = [dict(row) for row in history[:PAGE_SIZE]]
    report["next_offset"] = offset + PAGE_SIZE if len(history) > PAGE_SIZE and offset + PAGE_SIZE <= 10_000 else None
    # This period covers the entire workspace, even if the plan changed during it.
    bounds = await conn.fetchrow("SELECT now()-interval '30 days' AS starts_at,now() AS ends_at")
    movements = await conn.fetch(
        """SELECT kind,count(*) AS entries,sum(minutes_delta)::bigint AS minutes
           FROM billing_ledger WHERE tenant_id=$1 AND created_at>=$2 AND created_at<=$3
           GROUP BY kind ORDER BY kind""", tenant_id, bounds["starts_at"], bounds["ends_at"])
    report["movements"] = [dict(row) for row in movements]
    totals = await conn.fetchrow(
        """SELECT count(*) AS observed_events,count(cost_usd) AS priced_events,
                  sum(cost_usd) AS known_subtotal,count(DISTINCT call_id) AS linked_calls
             FROM tenant_provider_cost_events
            WHERE tenant_id=$1 AND occurred_at>=$2 AND occurred_at<=$3""",
        tenant_id, bounds["starts_at"], bounds["ends_at"])
    subtotal = _money(totals["known_subtotal"])
    # Statement lines can overlap an observed event. Never add these amounts.
    assigned = await conn.fetchrow(
        """SELECT count(*) AS lines,count(DISTINCT invoice_digest) AS statements,
                  count(DISTINCT call_id) AS calls,sum(amount_usd) AS subtotal
             FROM tenant_supplier_charges
            WHERE tenant_id=$1 AND occurred_at>=$2 AND occurred_at<=$3""",
        tenant_id, bounds["starts_at"], bounds["ends_at"])
    report["costs"] = {
        **dict(bounds), "observed_events": totals["observed_events"], "priced_events": totals["priced_events"],
        "linked_calls": totals["linked_calls"], "known_subtotal_usd": subtotal,
        "coverage": "partial" if subtotal is not None else "unavailable",
        "assigned": {
            "lines": assigned["lines"], "statements": assigned["statements"], "calls": assigned["calls"],
            "subtotal_usd": _money(assigned["subtotal"]),
        } if assigned["lines"] else None,
    }
    return report
