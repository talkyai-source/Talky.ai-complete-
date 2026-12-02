"""Repair PayPal minute-bundle orders that were paid but never finished here.

The browser return and the PayPal notice normally finish an order. If both are
lost (the customer closed the tab and a notice failed), the order stays pending
and the customer has paid without minutes. Every five minutes this reads the
orders that are 10-15 minutes, 1 hour, 6 hours, 24 hours, 72 hours and 7 days
old (one order is read once per window) and asks the existing
``PayPalTopupService.settle_paypal_order`` to finish them. That function is the
ONLY way minutes are given here: row lock, amount checks and the unique ledger
event id all stay in one place.

A payment PayPal holds as pending for an hour or more, or that cannot be settled,
leaves one review row (``_record_review``) that the health watch already counts.
Log lines carry short ids only, never an amount, an email or an error's text.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import asyncpg

from app.core.db_utils import acquire_with_tenant
from app.domain.services.paypal_client import PayPalError, PayPalNotConfigured
from app.domain.services.paypal_topups import PayPalTopupError, PayPalTopupService

logger = logging.getLogger(__name__)

BUCKET_SECONDS = 300
WINDOW_BUCKETS = (2, 12, 72, 288, 864, 2016)  # 10-15m, 60-65m, 6h, 24h, 72h, 7d
MAX_ORDERS_PER_RUN = 50
MAX_UNREACHABLE_PER_RUN = 3
REVIEW_AFTER = timedelta(hours=1)
RULE_PENDING = "capture_pending"
RULE_SETTLE_ERROR = "sweep_settle_error"
_TENANT_PAGE = 500
# A passing database or network fault: the next window simply tries again, no review.
_TRANSIENT_ERRORS = (
    asyncpg.PostgresError, asyncpg.InterfaceError, asyncio.TimeoutError, TimeoutError,
    ConnectionError, OSError,
)

Q_ACCOUNTS = (
    "SELECT id FROM tenants WHERE ($1::uuid IS NULL OR id > $1::uuid) ORDER BY id LIMIT $2"
)
Q_DUE = (
    "SELECT id, provider_session_id, $4::timestamptz - created_at AS age FROM topup_orders "
    "WHERE tenant_id = $1::uuid AND provider = 'paypal' AND status = 'pending' "
    "AND provider_session_id IS NOT NULL "
    "AND FLOOR(EXTRACT(EPOCH FROM ($4::timestamptz - created_at)) / 300)::int = ANY($2::int[]) "
    "ORDER BY created_at LIMIT $3"
)


def _short(value: Any) -> str:
    return str(value)[:8]


async def _account_ids(pool: Any) -> list[Any]:
    ids: list[Any] = []
    cursor = None
    while True:
        async with acquire_with_tenant(pool, None) as conn:
            page = await conn.fetch(Q_ACCOUNTS, cursor, _TENANT_PAGE)
        if not page:
            return ids
        ids.extend(row["id"] for row in page)
        cursor = page[-1]["id"]


async def _due_orders(pool: Any, tenant_id: Any, limit: int, as_of: datetime) -> list[Any]:
    async with acquire_with_tenant(pool, tenant_id) as conn:
        return list(await conn.fetch(Q_DUE, tenant_id, list(WINDOW_BUCKETS), limit, as_of))


async def sweep_paypal_topups(pool: Any, *, service: Any = None,
                              limit: int = MAX_ORDERS_PER_RUN,
                              as_of: datetime | None = None) -> dict:
    """One pass. Never raises (except cancellation); returns what it did.

    ``stopped``: none | not_configured | paypal_unreachable | run_limit | no_accounts.
    All windows of one pass are measured against one time (``as_of``).
    """
    if as_of is None:
        as_of = datetime.now(timezone.utc)
    counts: dict[str, Any] = {
        "accounts": 0, "checked": 0, "paid": 0, "pending": 0, "not_approved": 0,
        "declined": 0, "missing": 0, "reviews": 0, "unreadable": 0, "errors": 0,
        "account_failures": 0, "stopped": "none",
    }
    try:
        accounts = await _account_ids(pool)
    except Exception as exc:
        logger.error("paypal_topup_sweep_accounts_failed error=%s", type(exc).__name__)
        return counts
    if not accounts:
        logger.warning("paypal_topup_sweep_no_accounts")
        counts["stopped"] = "no_accounts"
        return counts
    if service is None:
        service = PayPalTopupService(pool)
    # Fair order: the starting account moves with the five-minute slot.
    start = (int(as_of.timestamp()) // BUCKET_SECONDS) % len(accounts)
    accounts = accounts[start:] + accounts[:start]

    budget = limit
    unreachable = 0
    for tenant_id in accounts:
        if counts["stopped"] != "none":
            break
        if budget <= 0:
            counts["stopped"] = "run_limit"
            break
        counts["accounts"] += 1
        try:
            rows = await _due_orders(pool, tenant_id, budget, as_of)
        except Exception as exc:
            counts["account_failures"] += 1
            logger.error("paypal_topup_sweep_account_failed tenant=%s error=%s",
                         _short(tenant_id), type(exc).__name__)
            continue
        for row in rows:
            if budget <= 0:
                counts["stopped"] = "run_limit"
                break
            budget -= 1
            counts["checked"] += 1
            age = row["age"]
            age_min = int(age.total_seconds() // 60)
            old = age >= REVIEW_AFTER
            ref = {"id": row["id"], "provider_session_id": row["provider_session_id"]}
            where = (_short(row["id"]), _short(tenant_id), age_min)
            try:
                result = await service.settle_paypal_order(paypal_order_id=row["provider_session_id"])
            except PayPalNotConfigured:
                counts["stopped"] = "not_configured"
                logger.warning("paypal_topup_sweep_not_configured order=%s tenant=%s age_min=%d", *where)
                break
            except PayPalError as exc:
                counts["unreadable"] += 1
                logger.warning(
                    "paypal_topup_sweep_unreadable order=%s tenant=%s age_min=%d status=%s name=%s retryable=%s",
                    *where, exc.status, exc.name, exc.retryable)
                if exc.retryable:
                    unreachable += 1
                    if unreachable >= MAX_UNREACHABLE_PER_RUN:
                        counts["stopped"] = "paypal_unreachable"
                        break
                continue
            except Exception as exc:
                if isinstance(exc, PayPalTopupError) and exc.code == "review":
                    counts["reviews"] += 1
                    logger.error("paypal_topup_sweep_review order=%s tenant=%s age_min=%d rule=%s",
                                 *where, str(exc))
                    await service._record_review(ref, str(exc))
                    continue
                counts["errors"] += 1
                if isinstance(exc, _TRANSIENT_ERRORS):
                    logger.warning(
                        "paypal_topup_sweep_order_failed order=%s tenant=%s age_min=%d error=%s transient=True",
                        *where, type(exc).__name__)
                    continue
                logger.error(
                    "paypal_topup_sweep_order_failed order=%s tenant=%s age_min=%d error=%s transient=False",
                    *where, type(exc).__name__)
                if old:
                    counts["reviews"] += 1
                    await service._record_review(ref, RULE_SETTLE_ERROR)
                continue

            status = getattr(result, "status", None) if result is not None else None
            if result is None:
                counts["missing"] += 1
                logger.warning("paypal_topup_sweep_order_missing order=%s tenant=%s age_min=%d", *where)
            elif status == "paid":
                counts["paid"] += 1
                logger.warning("paypal_topup_sweep_paid order=%s tenant=%s age_min=%d", *where)
            elif status == "pending":
                counts["pending"] += 1
                if old:
                    counts["reviews"] += 1
                    logger.error("paypal_topup_sweep_review order=%s tenant=%s age_min=%d rule=%s",
                                 *where, RULE_PENDING)
                    await service._record_review(ref, RULE_PENDING)
                else:
                    logger.warning("paypal_topup_sweep_pending order=%s tenant=%s age_min=%d", *where)
            elif status == "failed":
                counts["declined"] += 1
                logger.info("paypal_topup_sweep_declined order=%s tenant=%s age_min=%d", *where)
            else:
                counts["not_approved"] += 1

    if budget <= 0 and counts["stopped"] == "none":
        counts["stopped"] = "run_limit"
    if counts["checked"] or counts["errors"] or counts["account_failures"]:
        logger.info("paypal_topup_sweep_summary %s",
                    " ".join(f"{key}={value}" for key, value in counts.items()))
    return counts
