"""Repair pending Stripe minute bundles by re-reading the checkout through the normal ledger handler."""
from __future__ import annotations

import asyncio
import json
import logging
from datetime import UTC, datetime, timedelta

import asyncpg

from app.core.db import DatabasePoolTimeoutError
from app.core.db_utils import acquire_with_tenant
from app.domain.services.billing_topup_events import BillingTopupBusy, apply_topup_event
from app.domain.services.topup_service import BillingTopupReviewRequired

logger = logging.getLogger(__name__)

BUCKET_SECONDS = 300
WINDOW_BUCKETS = (2, 12, 72, 300, 864, 2016)  # 10 min, 1 h, 6 h, 25 h, 3 days, 7 days
MAX_ORDERS_PER_RUN = 50
MAX_UNREACHABLE_PER_RUN = 3
ORDER_SECONDS = 45
REVIEW_AFTER = timedelta(hours=25)
REVIEW_PREFIX = "local:stripe:topup:"
SWEEP_EVENT_PREFIX = "stripe-sweep:"

Q_ACCOUNTS = "SELECT id FROM tenants WHERE ($1::uuid IS NULL OR id > $1::uuid) ORDER BY id LIMIT $2"
Q_DUE = (
    "SELECT id, provider_session_id, price_cents, currency, $5::timestamptz - created_at AS age "
    "FROM topup_orders WHERE tenant_id = $1::uuid AND provider = 'stripe' AND status = 'pending' "
    "AND starts_with(provider_session_id, $4) "
    "AND ((created_at > $5::timestamptz - interval '7 days' AND "
    "FLOOR(EXTRACT(EPOCH FROM ($5::timestamptz - created_at)) / 300)::int = ANY($2::int[])) "
    "OR (created_at <= $5::timestamptz - interval '7 days' AND updated_at <= $5::timestamptz - interval '1 hour')) "
    "ORDER BY updated_at, id LIMIT $3"
)
Q_CLAIM_OVERDUE = (
    "UPDATE topup_orders SET updated_at=$4::timestamptz WHERE id=$1::uuid AND tenant_id=$2::uuid "
    "AND provider='stripe' AND provider_session_id=$3 AND status='pending' "
    "AND created_at <= $4::timestamptz - interval '7 days' AND updated_at <= $4::timestamptz - interval '1 hour'"
)
Q_STATUS = (
    "SELECT status FROM topup_orders WHERE id = $1::uuid AND tenant_id = $2::uuid "
    "AND provider = 'stripe' AND provider_session_id = $3"
)
Q_REVIEW = (
    "INSERT INTO processed_webhook_events (event_id,event_type,state,event_payload,legacy_claim,"
    "provider_mode,attempt_count,last_error_code,tenant_id) "
    "SELECT $1,'LOCAL.TOPUP.REVIEW','needs_review',$2::jsonb,FALSE,$3,1,$4,tenant_id "
    "FROM topup_orders WHERE tenant_id=$5::uuid AND id=$6::uuid AND provider='stripe' "
    "AND provider_session_id=$7 AND status='pending' ON CONFLICT (event_id) DO NOTHING"
)


async def _account_ids(pool):
    accounts = []
    cursor = None
    while True:
        async with acquire_with_tenant(pool, None) as conn:
            page = await conn.fetch(Q_ACCOUNTS, cursor, 500)
        accounts.extend(row["id"] for row in page)
        if len(page) < 500:
            return accounts
        cursor = page[-1]["id"]


async def _finish(pool, billing, tenant_id, row):
    """Collect provider evidence and commit the verified credit once, with no external writes."""
    session_id = row["provider_session_id"]
    async with asyncio.timeout(ORDER_SECONDS):
        # The ledger handler reads platform-only billing data in its transaction.
        async with acquire_with_tenant(pool, None) as conn:
            await conn.execute("SET LOCAL statement_timeout = '10000ms'")
            await conn.execute("SET LOCAL lock_timeout = '3000ms'")
            binding = (row["id"], tenant_id, session_id)
            if await conn.fetchval(Q_STATUS, *binding) != "pending":
                return "already_closed"
            result = await apply_topup_event(
                conn, billing, "checkout.session.completed", {"id": session_id},
                SWEEP_EVENT_PREFIX + session_id,
            )
            # Keep the discovery binding through commit even if a checkout is rebound while we read Stripe.
            status = await conn.fetchval(Q_STATUS, *binding)
            if not status or result.get("tenant_id") != str(tenant_id):
                raise BillingTopupReviewRequired("session_order_terms_mismatch", tenant_id)
            return status


async def _record_review(pool, mode, tenant_id, row, rule):
    """Leave one staff review per order and rule, preserving prior staff decisions."""
    order_id = row["id"]
    payload = {"data": {"object": {
        "id": row["provider_session_id"], "mode": "payment",
        "metadata": {"purpose": "minute_topup", "tenant_id": str(tenant_id), "order_id": str(order_id)},
        "amount_total": row["price_cents"], "currency": str(row["currency"]).lower(),
    }}}
    async with acquire_with_tenant(pool, None) as conn:
        result = await conn.execute(
            Q_REVIEW, f"{REVIEW_PREFIX}{order_id}:{rule}", json.dumps(payload), mode,
            rule, tenant_id, order_id, row["provider_session_id"],
        )
    return result == "INSERT 0 1"


def _stripe_unreachable(exc):
    if isinstance(exc, DatabasePoolTimeoutError):
        return False
    if isinstance(exc, TimeoutError):
        return True
    import stripe

    return isinstance(exc, stripe.APIConnectionError | stripe.APIError | stripe.RateLimitError | stripe.AuthenticationError | stripe.PermissionError)


async def sweep_stripe_topups(pool, *, billing=None, limit=MAX_ORDERS_PER_RUN, as_of=None):
    """Verify up to 50 due checkouts. A provider outage stops the pass after three failures."""
    if billing is None:
        from app.core.postgres_adapter import PostgresClient
        from app.domain.services.billing_service import BillingService
        billing = BillingService(PostgresClient(pool))
    counts = dict(accounts=0, checked=0, paid=0, cancelled=0, open=0, reviews=0, busy=0,
                  unreachable=0, errors=0, account_failures=0, stopped="none")
    mode = billing.billing_mode
    if mode not in {"test", "live"}:
        counts["stopped"] = "not_configured"
        return counts
    as_of = as_of or datetime.now(UTC)
    try:
        accounts = await _account_ids(pool)
    except Exception as exc:
        counts["errors"] += 1
        counts["stopped"] = "accounts_unavailable"
        logger.error("stripe_topup_sweep_accounts_failed error=%s", type(exc).__name__)
        return counts
    if not accounts:
        counts["stopped"] = "no_accounts"
        return counts
    start = int(as_of.timestamp()) // BUCKET_SECONDS % len(accounts)
    budget = min(limit, MAX_ORDERS_PER_RUN)
    for tenant_id in accounts[start:] + accounts[:start]:
        if counts["checked"] >= budget or counts["unreachable"] >= MAX_UNREACHABLE_PER_RUN:
            break
        counts["accounts"] += 1
        try:
            async with acquire_with_tenant(pool, tenant_id) as conn:
                rows = await conn.fetch(Q_DUE, tenant_id, list(WINDOW_BUCKETS), budget - counts["checked"],
                                        f"cs_{mode}_", as_of)
        except Exception as exc:
            counts["account_failures"] += 1
            logger.error("stripe_topup_sweep_account_failed tenant=%.8s error=%s", str(tenant_id), type(exc).__name__)
            continue
        for row in rows:
            counts["checked"] += 1
            rule = None
            age = row["age"]
            where = (str(row["id"])[:8], str(tenant_id)[:8], int(age.total_seconds() // 60))
            try:
                if age >= timedelta(days=7):
                    # Beyond the last checkout window, persist an attempt before provider I/O.
                    # Slow/failed checkouts rotate to the back even if the process is restarted.
                    async with acquire_with_tenant(pool, tenant_id) as conn:
                        claim = await conn.execute(Q_CLAIM_OVERDUE, row["id"], tenant_id, row["provider_session_id"], as_of)
                    if claim != "UPDATE 1":
                        continue
                status = await _finish(pool, billing, tenant_id, row)
            except BillingTopupBusy:
                counts["busy"] += 1
                continue
            except BillingTopupReviewRequired as exc:
                rule = exc.code
            except Exception as exc:
                if _stripe_unreachable(exc):
                    counts["unreachable"] += 1
                    logger.warning("stripe_topup_sweep_unreachable order=%s tenant=%s age_min=%d error=%s",
                                   *where, type(exc).__name__)
                    if counts["unreachable"] >= MAX_UNREACHABLE_PER_RUN:
                        break
                    continue
                counts["errors"] += 1
                logger.error("stripe_topup_sweep_order_failed order=%s tenant=%s age_min=%d error=%s",
                             *where, type(exc).__name__)
                if not isinstance(exc, asyncpg.PostgresError | asyncpg.InterfaceError | OSError):
                    rule = "sweep_error"
            else:
                if status == "paid":
                    counts["paid"] += 1
                    logger.warning("stripe_topup_sweep_paid order=%s tenant=%s age_min=%d", *where)
                elif status in {"cancelled", "failed"}:
                    counts["cancelled"] += 1
                elif status == "pending":
                    counts["open"] += 1
                    rule = "sweep_not_settled"
            if rule and age >= REVIEW_AFTER:
                try:
                    if await _record_review(pool, mode, tenant_id, row, rule):
                        counts["reviews"] += 1
                        logger.error("stripe_topup_sweep_review order=%s tenant=%s age_min=%d rule=%s", *where, rule)
                except Exception as exc:
                    counts["errors"] += 1
                    logger.error("stripe_topup_sweep_review_not_recorded order=%s error=%s", where[0], type(exc).__name__)
            elif rule and rule != "sweep_not_settled":
                logger.warning("stripe_topup_sweep_review_later order=%s tenant=%s age_min=%d rule=%s", *where, rule)
    if counts["unreachable"] >= MAX_UNREACHABLE_PER_RUN:
        counts["stopped"] = "stripe_unreachable"
    elif counts["checked"] >= budget:
        counts["stopped"] = "run_limit"
    if counts["checked"] or counts["account_failures"]:
        logger.info("stripe_topup_sweep_summary %s", counts)
    return counts
