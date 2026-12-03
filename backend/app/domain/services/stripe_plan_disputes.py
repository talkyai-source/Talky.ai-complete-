"""Stop renewal of the disputed Stripe subscription. The webhook only records the dispute."""

from __future__ import annotations

import asyncio
import json
import logging
import time

from app.core.db_utils import acquire_with_tenant
from app.domain.services.billing_checkout import CheckoutError, _id, _object, subscription_period
from app.domain.services.billing_state_events import (
    BillingStateBusy, BillingStateReviewRequired, _current, _invoice_for_adjustment, _lock, invoice_subscription_id,
)
from app.domain.services.subscription_status import CANCELLED, INCOMPLETE_EXPIRED, canonical

logger = logging.getLogger(__name__)
MAX_STEPS_PER_RUN = 20
_STOP_TAG = "talklee_dispute_renewal_stop"
_Q_ACCOUNTS = "SELECT id FROM tenants WHERE ($1::uuid IS NULL OR id > $1::uuid) ORDER BY id LIMIT 500"
_Q_DUE = (
    "SELECT stripe_subscription_id FROM subscriptions WHERE tenant_id=$1::uuid "
    "AND metadata->'dispute'->>'status' IN ('open','lost','won') "
    "AND (metadata->'dispute'->>'id',metadata->'dispute'->>'status') IS DISTINCT FROM "
    "(metadata->'dispute_stop'->>'dispute_id',metadata->'dispute_stop'->>'done') "
    "ORDER BY md5(stripe_subscription_id || $3::text) LIMIT $2"
)
_Q_READ = (
    "SELECT stripe_customer_id, metadata FROM subscriptions WHERE tenant_id=$1::uuid AND stripe_subscription_id=$2"
)
_Q_MARK = (
    "UPDATE subscriptions SET metadata=metadata || jsonb_build_object('dispute_stop', $5::jsonb), updated_at=now() "
    "WHERE tenant_id=$1::uuid AND stripe_subscription_id=$2 AND metadata->'dispute'->>'id'=$3 "
    "AND metadata->'dispute'->>'status'=$4"
)
_Q_REVIEW = (
    "INSERT INTO processed_webhook_events(event_id,event_type,state,event_payload,legacy_claim,provider_mode,"
    "attempt_count,last_error_code,tenant_id) VALUES ($1,'LOCAL.PLAN.REVIEW','needs_review',$2::jsonb,"
    "false,$3,1,$4,$5::uuid) ON CONFLICT(event_id) DO UPDATE SET state='needs_review',"
    "attempt_count=processed_webhook_events.attempt_count+1 "
    "WHERE processed_webhook_events.state='dismissed' AND $6::boolean"
)


async def record_dispute_review(conn, mode, tenant, dispute_id, code, *, reopen=False):
    payload = {"data": {"object": {"id": dispute_id, "mode": "subscription", "metadata": {"tenant_id": str(tenant)}}}}
    await conn.execute(_Q_REVIEW, f"local:stripe:plan-dispute:{dispute_id}:{code}",
                       json.dumps(payload), mode, code, tenant, reopen)


async def _apply(conn, billing, tenant, sub_id):
    # The webhook and every worker replica use the same per-subscription advisory lock.
    # Read the current row AFTER acquiring it. No account row is locked across Stripe I/O.
    await _lock(conn, billing, "subscription", sub_id)
    row = await conn.fetchrow(_Q_READ, tenant, sub_id)
    if not row:
        return "changed"
    metadata = _object(row["metadata"])
    dispute = _object(metadata.get("dispute"))
    previous = _object(metadata.get("dispute_stop"))
    dispute_id, step = dispute.get("id"), dispute.get("status")
    if not dispute_id or step not in {"open", "lost", "won"}:
        return "changed"
    if (dispute_id, step) == (previous.get("dispute_id"), previous.get("done")):
        return "changed"

    try:
        action, review = await _provider_step(conn, billing, sub_id, row["stripe_customer_id"],
                                              dispute_id, step, previous)
    except Exception as exc:
        # The financial change can have succeeded even when the SDK timed out. Leave the
        # local step pending. Re-reading terminal state / the provider marker makes retry safe.
        logger.warning("stripe_plan_dispute_unconfirmed step=%s error=%s", step, type(exc).__name__)
        code = ("plan_dispute_binding_review" if isinstance(exc, BillingStateReviewRequired) or step == "won"
                else f"plan_dispute_{step}_failed")
        await record_dispute_review(conn, billing.billing_mode, tenant, dispute_id, code, reopen=True)
        if isinstance(exc, (asyncio.TimeoutError, ConnectionError)) or type(exc).__name__ in {
            "APIConnectionError", "AuthenticationError", "RateLimitError"
        }:
            return "unreachable"
        return "failed"

    marker = json.dumps({"dispute_id": dispute_id, "done": step, "action": action})
    if await conn.execute(_Q_MARK, tenant, sub_id, dispute_id, step, marker) != "UPDATE 1":
        return "changed"
    if review:
        await record_dispute_review(conn, billing.billing_mode, tenant, dispute_id, review)
    return step


def _renewal_off(sub):
    if sub.get("cancel_at_period_end") is True or canonical(sub.get("status")) in {CANCELLED, INCOMPLETE_EXPIRED}:
        return True
    cancel_at = sub.get("cancel_at")
    if cancel_at is None:
        return False
    # A custom cancellation beyond the current term still permits an intervening renewal.
    if type(cancel_at) is not int:
        raise BillingStateReviewRequired("subscription_period_unavailable")
    try:
        _, period_end = subscription_period(sub)
    except CheckoutError as exc:
        raise BillingStateReviewRequired("subscription_period_unavailable") from exc
    return cancel_at <= period_end.timestamp()


async def _provider_step(conn, billing, sub_id, customer, dispute_id, step, previous):
    dispute = await _current(billing, "Dispute", dispute_id)
    provider_status = dispute.get("status")
    valid = {"open": {"needs_response", "under_review"}, "lost": {"lost"}, "won": {"won"}}
    if provider_status not in valid[step]:
        raise BillingStateReviewRequired("dispute_status_changed")
    sub = await _current(billing, "Subscription", sub_id)
    if not customer or _id(sub.get("customer")) != customer:
        raise BillingStateReviewRequired("subscription_customer_mismatch")
    ours = _object(sub.get("metadata")).get(_STOP_TAG) == dispute_id
    if step == "won":
        stopped = ours or (previous.get("dispute_id") == dispute_id and previous.get("action") == "renewal_stopped")
        return ("renewal_stopped", "plan_dispute_won_renewal_off") if stopped and _renewal_off(sub) else ("unchanged", None)
    rule = f"plan_dispute_{step}"
    if canonical(sub.get("status")) in {CANCELLED, INCOMPLETE_EXPIRED}:
        return "ended", rule

    # Never cancel a different subscription, even a replacement on the same Stripe customer.
    charge_id = _id(dispute.get("charge"))
    if not charge_id:
        raise BillingStateReviewRequired("dispute_charge_missing")
    invoice_id = await _invoice_for_adjustment(conn, billing, "charge.refunded", {"id": charge_id})
    if not invoice_id:
        raise BillingStateReviewRequired("invoice_not_recorded")
    invoice = await _current(billing, "Invoice", invoice_id)
    if invoice_subscription_id(invoice) != sub_id or _id(invoice.get("customer")) != customer:
        raise BillingStateReviewRequired("disputed_subscription_unrecorded")

    if step == "open":
        if _renewal_off(sub):
            return ("renewal_stopped" if ours else "renewal_off"), rule
        updated = await billing._stripe_call(
            "Subscription", "update", sub_id, cancel_at_period_end=True, metadata={_STOP_TAG: dispute_id},
            idempotency_key=f"dispute-stop-renewal:{dispute_id}",
        )
        confirmed = updated.get("cancel_at_period_end") is True and _object(updated.get("metadata")).get(_STOP_TAG) == dispute_id
        action = "renewal_stopped"
    else:
        updated = await billing._stripe_call(
            "Subscription", "cancel", sub_id, invoice_now=False, prorate=False,
            idempotency_key=f"dispute-lost-cancel:{dispute_id}",
        )
        confirmed = canonical(updated.get("status")) == CANCELLED
        action = "cancelled"
    if (not confirmed or updated.get("id") != sub_id or _id(updated.get("customer")) != customer
            or updated.get("livemode") is not (billing.billing_mode == "live")):
        raise RuntimeError("stripe_subscription_change_unconfirmed")
    return action, rule


async def stop_disputed_plans(pool, *, billing=None, limit=MAX_STEPS_PER_RUN):
    """Bounded reminder-worker pass. Each outcome and its staff review commit together."""
    if billing is None:
        from app.core.postgres_adapter import PostgresClient
        from app.domain.services.billing_service import BillingService
        billing = BillingService(PostgresClient(pool))
    counts = dict(accounts=0, checked=0, open=0, lost=0, won=0, failed=0, changed=0, busy=0,
                  errors=0, unreachable=0, account_failures=0, stopped="none")
    if billing.billing_mode not in {"test", "live"}:
        counts["stopped"] = "not_configured"
        return counts

    cursor, accounts = None, []
    try:
        while True:
            async with acquire_with_tenant(pool, None) as conn:
                page = await conn.fetch(_Q_ACCOUNTS, cursor)
            if not page:
                break
            accounts.extend(r["id"] for r in page)
            cursor = accounts[-1]
            if len(page) < 500:
                break
    except Exception as exc:
        logger.error("stripe_plan_disputes_accounts_failed error=%s", type(exc).__name__)
        counts["account_failures"] += 1
        return counts
    if not accounts:
        counts["stopped"] = "no_accounts"
        return counts

    slot = int(time.time()) // 300
    start = slot % len(accounts)
    limit = min(max(limit, 0), MAX_STEPS_PER_RUN)
    for tenant in accounts[start:] + accounts[:start]:
        if counts["checked"] >= limit:
            counts["stopped"] = "run_limit"
            break
        counts["accounts"] += 1
        try:
            async with acquire_with_tenant(pool, tenant) as conn:
                rows = await conn.fetch(_Q_DUE, tenant, limit - counts["checked"], str(slot))
        except Exception as exc:
            logger.error("stripe_plan_disputes_account_failed error=%s", type(exc).__name__)
            counts["account_failures"] += 1
            continue
        for row in rows:
            counts["checked"] += 1
            try:
                async with acquire_with_tenant(pool, None) as conn:
                    outcome = await _apply(conn, billing, tenant, row["stripe_subscription_id"])
                counts[outcome] += 1
            except BillingStateBusy:
                counts["busy"] += 1
            except Exception as exc:
                logger.error("stripe_plan_dispute_not_recorded error=%s", type(exc).__name__)
                counts["errors"] += 1
            if counts["unreachable"] >= 3:
                counts["stopped"] = "stripe_unreachable"
                return counts
    return counts
