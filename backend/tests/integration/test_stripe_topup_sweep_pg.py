"""Real PostgreSQL and production ledger code, with synthetic Stripe reads and no external writes."""
import asyncio
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
import pytest_asyncio

from app.core.db_utils import acquire_with_tenant
from app.domain.services import stripe_topup_sweep as sweep
from app.domain.services.billing_webhooks import BillingWebhookRetryable
from tests.integration.test_billing_topup_events import (  # noqa: F401
    event,
    process,
    state,
    topup_db,
)
from tests.integration.test_billing_webhook_migration import webhook_db  # noqa: F401

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def checkout(topup_db, monkeypatch):  # noqa: F811
    fixture = topup_db
    fixture.as_of = datetime.now(UTC)
    fixture.session_id = "cs_test_" + uuid4().hex
    fixture.data.session["id"] = fixture.session_id
    async with acquire_with_tenant(fixture.db.admin, None) as conn:
        await conn.execute(
            "UPDATE topup_orders SET provider_session_id=$1, created_at=$2 WHERE id=$3",
            fixture.session_id, fixture.as_of - timedelta(minutes=62), fixture.order["id"],
        )
    # The shared disposable database retains append-only records from other tests.
    async def own_account(pool):
        return [fixture.db.tenant]
    monkeypatch.setattr(sweep, "_account_ids", own_account)
    return fixture


async def repair(fixture, **kwargs):
    return await sweep.sweep_stripe_topups(fixture.db.pool, billing=fixture.billing, as_of=fixture.as_of, **kwargs)


async def test_paid_once_without_notification_then_late_notification(checkout):
    assert (await repair(checkout))["paid"] == 1
    assert (await repair(checkout))["checked"] == 0
    first = await state(checkout)
    assert first["order"] == "paid" and first["allocated"] == first["enforced"] == 1250
    assert not first["notifications"] and not first["receipts"]
    async with acquire_with_tenant(checkout.db.admin, None) as conn:
        assert await conn.fetchval(
            "SELECT provider_event_id FROM billing_ledger WHERE order_id=$1",
            checkout.order["id"],
        ) == "stripe-sweep:" + checkout.session_id
    await process(checkout, event(checkout, "late"))
    after = await state(checkout)
    assert after["ledger"] == first["ledger"] and len(after["ledger"]) == 1
    assert after["notifications"][0]["status"] == "unknown"


async def test_mismatch_after_checkout_expiry_leaves_one_review_and_no_credit(checkout):
    checkout.as_of += timedelta(hours=24)
    checkout.data.session["amount_total"] -= 100
    assert (await repair(checkout))["reviews"] == 1
    assert (await repair(checkout))["reviews"] == 0
    review_id = f"local:stripe:topup:{checkout.order['id']}:session_order_terms_mismatch"
    async with acquire_with_tenant(checkout.db.admin, None) as conn:
        row = await conn.fetchrow(
            "SELECT tenant_id,state,event_payload FROM processed_webhook_events WHERE event_id=$1", review_id,
        )
    assert row["tenant_id"] == checkout.db.tenant and row["state"] == "needs_review"
    assert row["event_payload"]["data"]["object"]["amount_total"] == 2500
    result = await state(checkout)
    assert result["order"] == "pending" and result["ledger"] == []


async def test_expired_checkout_closes_without_grant(checkout):
    checkout.data.session.update(status="expired", payment_status="unpaid")
    assert (await repair(checkout))["cancelled"] == 1
    result = await state(checkout)
    assert result["order"] == "cancelled" and not result["ledger"] and not result["notifications"]


async def test_discovery_excludes_a_checkout_from_another_mode(checkout):
    checkout.billing.billing_mode = "live"
    assert (await repair(checkout))["checked"] == 0
    assert not checkout.data.calls


async def test_overdue_backlog_rotates_past_an_unresolved_order_and_recovers_historical_payment(checkout):
    older_order = uuid4()
    async with acquire_with_tenant(checkout.db.admin, None) as conn:
        await conn.execute(
            "UPDATE topup_orders SET created_at=$2,updated_at=$2 WHERE id=$1",
            checkout.order["id"], checkout.as_of - timedelta(days=12),
        )
        await conn.execute(
            """INSERT INTO topup_orders(id,tenant_id,package_code,minutes,price_cents,currency,
               status,provider,provider_session_id,created_at,updated_at)
               SELECT $1,tenant_id,package_code,minutes,price_cents,currency,status,provider,$2,$3,$3
               FROM topup_orders WHERE id=$4""",
            older_order, "cs_test_unresolved_" + uuid4().hex, checkout.as_of - timedelta(days=17), checkout.order["id"],
        )
    assert (await repair(checkout, limit=1))["paid"] == 0
    assert (await repair(checkout, limit=1))["paid"] == 1
    assert (await repair(checkout, limit=1))["checked"] == 0
    assert (await state(checkout))["allocated"] == 1250
    checkout.as_of += timedelta(hours=1, seconds=1)
    assert (await repair(checkout, limit=1))["checked"] == 1


async def test_concurrent_webhook_and_sweep_cannot_double_credit(checkout):
    notice = event(checkout, "overlap")
    results = await asyncio.gather(repair(checkout), process(checkout, notice), return_exceptions=True)
    assert isinstance(results[0], dict)
    if isinstance(results[1], BillingWebhookRetryable):
        await process(checkout, notice)
    else:
        assert isinstance(results[1], dict)
    after = await state(checkout)
    assert after["order"] == "paid" and after["allocated"] == after["enforced"] == 1250
    assert len(after["ledger"]) == 1
