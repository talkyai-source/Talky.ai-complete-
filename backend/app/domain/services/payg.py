"""Pay as you go: prepaid minutes without a subscription (owner decision 31 Oct 2026).

Subscribers in good standing (a plan held through Stripe or PayPal) buy ``subscriber`` top-up bundles. Every other
account that may place calls buys ``payg`` bundles; the first paid bundle moves
an account with no plan onto the prepaid ``payg`` plan. An account the call
guard would refuse (suspended, archived, cancelled, unpaid) cannot buy minutes,
so a purchase can never reopen it.
"""
from __future__ import annotations

from typing import Any, Optional

from app.domain.services.appsumo import is_grant_plan
from app.domain.services.subscription_status import (
    ACTIVE,
    INACTIVE,
    SUBSCRIPTION_BLOCKED_STATUSES,
    TRIALING,
    canonical,
)
from app.domain.services.telephony.call_authority import read_call_authority

PAYG_PLAN_ID = "payg"
SUBSCRIBER = "subscriber"
PAYG = "payg"
AUDIENCES = (SUBSCRIBER, PAYG)


def displayed_subscription_status(stored: Any, plan_id: Any) -> Optional[str]:
    """The status to show for an account; never written back (G6).

    Signup stores ``inactive`` and the first paid prepaid bundle only sets
    ``plan_id = 'payg'``: a prepaid account never has a subscription. Calls
    already allow ``inactive``, so only the shown status was wrong. Any other
    stored value (suspended, past_due, ...) is returned unchanged. Inbound
    routing still reads the stored value; that is not changed here.
    """
    if (plan_id == PAYG_PLAN_ID or is_grant_plan(plan_id)) and canonical(stored) in ("", INACTIVE):
        return ACTIVE
    return stored


class PurchaseRefused(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def purchase_audience(subscription_ref: Optional[str], subscription_status: Any) -> str:
    """Which minute bundles this account may buy, or why it may buy none.

    Any truthy ``subscription_ref`` means the account holds a plan
    subscription, with Stripe or PayPal.
    """
    status = canonical(subscription_status)
    if subscription_ref:
        if status in {ACTIVE, TRIALING}:
            return SUBSCRIBER
        raise PurchaseRefused(
            "subscription_not_in_good_standing",
            "Settle your subscription in Manage subscription before buying minutes.",
        )
    if status in SUBSCRIPTION_BLOCKED_STATUSES:
        raise PurchaseRefused(
            "account_cannot_buy_minutes",
            "This account cannot buy minutes. Contact support.",
        )
    return PAYG


async def tenant_purchase_audience(conn, tenant_id: str) -> str:
    """The audience for ``tenant_id``, refusing any account barred from calling.

    The account's status, a pending deletion and formal holds come from the
    call authority every call path uses (QA F13-07: they were ignored here).
    ``conn`` must be a service-scoped read, as in the call guard: the formal
    parent and hold rows belong to other tenants. Raises
    ``CallAuthorityUnavailable`` when that authority cannot be read.
    """
    authority = await read_call_authority(conn, tenant_id)
    if not authority.allowed:
        raise PurchaseRefused(
            "account_cannot_buy_minutes",
            "This account cannot buy minutes. Contact support.",
        )
    row = await conn.fetchrow(
        "SELECT stripe_subscription_id, subscription_status, plan_id FROM tenants WHERE id = $1::uuid",
        str(tenant_id),
    )
    if row is None:
        raise PurchaseRefused("account_cannot_buy_minutes", "This account cannot buy minutes. Contact support.")
    if is_grant_plan(row.get("plan_id")):
        allowed = await conn.fetchval(
            """SELECT d.allow_topups FROM appsumo_licenses l JOIN LATERAL public.appsumo_read_terms(l.version) d ON true
               WHERE l.tenant_id=$1::uuid AND l.state='active' AND $2='appsumo-'||d.version""",
            str(tenant_id), row["plan_id"],
        )
        if not allowed:
            raise PurchaseRefused("topups_unavailable", "This AppSumo tier does not include top-up purchases.")
    reference = row["stripe_subscription_id"]
    if not reference:
        from app.domain.services.paypal_subscriptions import held_subscription_exists

        if await held_subscription_exists(conn, str(tenant_id)):
            reference = "paypal"
    return purchase_audience(reference, row["subscription_status"])
