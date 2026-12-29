"""A deal can hold new calls without blocking sign-in or calls already in progress."""
from __future__ import annotations

from dataclasses import dataclass

from . import PAUSED_PLAN, is_grant_plan


@dataclass(frozen=True, slots=True)
class AdmissionPolicy:
    atomic_reservation: bool = False
    refusal: str | None = None


async def admission_policy(conn, tenant_id) -> AdmissionPolicy:
    # Do not require carrier or ordinary call readers to access private buyer records.
    row = await conn.fetchrow(
        """SELECT plan_id,minutes_allocated,allowance_anchor_at,stripe_subscription_id FROM tenants
           WHERE id=$1::uuid AND (plan_id='appsumo:paused' OR plan_id LIKE 'appsumo-%')""", str(tenant_id))
    if not row:
        return AdmissionPolicy()
    plan = row.get("plan_id")
    if plan == PAUSED_PLAN:
        return AdmissionPolicy(refusal="license_revoked")
    if not is_grant_plan(plan):
        return AdmissionPolicy()
    terms = await conn.fetchrow(
        "SELECT minutes,billing_model,agents FROM plans WHERE id=$1", plan)
    if (not terms or terms["billing_model"] != "prepaid" or not terms["minutes"]
            or terms["minutes"] != row["minutes_allocated"] or row["allowance_anchor_at"] is None
            or row["stripe_subscription_id"]):
        return AdmissionPolicy(refusal="metering_unavailable")
    deployed = await conn.fetchval(
        """SELECT count(*) FROM campaigns WHERE tenant_id=$1::uuid
           AND status IN ('running','scheduled')""", str(tenant_id))
    if deployed > terms["agents"]:
        return AdmissionPolicy(refusal="deal_agents")
    return AdmissionPolicy(atomic_reservation=True)
