"""The PayPal bundles sweep against a migrated PostgreSQL, as a restricted NOSUPERUSER NOBYPASSRLS role.

Proves that the sweep reads only the unfinished PayPal orders in their time windows, that a paid
order is credited once through the existing settle path, and that a payment that does not match
leaves the one review row the health alert already counts. PayPal itself is a small fake.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio

from app.domain.services import paypal_topup_sweep as sweep
from app.domain.services.paypal_topups import PayPalTopupService
from tests.integration.test_payg_pg import payg_db  # noqa: F401
from tests.integration.test_payment_reviews_pg import _ALERT_COUNT

pytestmark = pytest.mark.integration

PRICE = 2500
MINUTES = 250


class FakePayPal:
    """Answers get_order only: COMPLETED with one capture for A and D, CREATED for the rest."""

    def __init__(self, orders, suffix):
        self.orders = orders  # key -> (order uuid, paypal order id)
        self.suffix = suffix
        self.reads = []

    async def get_order(self, paypal_order_id):
        self.reads.append(paypal_order_id)
        for key, amount in (("A", "25.00"), ("D", "24.00")):
            order_id, session_id = self.orders[key]
            if paypal_order_id == session_id:
                return {
                    "id": session_id,
                    "status": "COMPLETED",
                    "purchase_units": [{
                        "reference_id": str(order_id),
                        "custom_id": str(order_id),
                        "payments": {"captures": [{
                            "id": f"CAP-{key}-{self.suffix}",
                            "status": "COMPLETED",
                            "custom_id": str(order_id),
                            "amount": {"currency_code": "GBP", "value": amount},
                        }]},
                    }],
                }
        return {"id": paypal_order_id, "status": "CREATED"}


async def _insert(db, tenant, provider, status, age, session_id):
    order_id = uuid4()
    await db.owner.execute(
        """INSERT INTO topup_orders (id, tenant_id, package_code, minutes, price_cents, currency, status,
               provider, provider_session_id, created_at)
           VALUES ($1, $2, 'sweep_pack', $3, $4, 'GBP', $5, $6, $7, NOW() - $8::interval)""",
        order_id, tenant, MINUTES, PRICE, status, provider, session_id, age,
    )
    return order_id


@pytest_asyncio.fixture
async def world(payg_db):  # noqa: F811 - imported pytest fixture
    db = payg_db
    suffix = uuid4().hex[:8]
    tenant = db.tenants["subscriber"]
    orders = {}
    for key, provider, status, age in (
        ("A", "paypal", "pending", timedelta(minutes=12)),
        ("B", "paypal", "pending", timedelta(minutes=30)),
        ("C", "stripe", "pending", timedelta(minutes=12)),
        ("D", "paypal", "pending", timedelta(minutes=61)),
        ("E", "paypal", "paid", timedelta(minutes=12)),
    ):
        session_id = f"ORDER-{key}-{suffix}"
        orders[key] = (await _insert(db, tenant, provider, status, age, session_id), session_id)
    client = FakePayPal(orders, suffix)
    review_events = [f"local:review:{orders['D'][0]}:amount_mismatch"]
    try:
        yield db, orders, client, PayPalTopupService(db.pool, client=client), suffix, review_events
    finally:
        await db.owner.execute(
            "DELETE FROM paypal_webhook_review_log WHERE event_id = ANY($1::text[])", review_events)
        await db.owner.execute(
            "DELETE FROM paypal_webhook_events WHERE event_id = ANY($1::text[])", review_events)


async def _ledger_rows(db, event_id):
    return await db.owner.fetchval(
        "SELECT count(*) FROM billing_ledger WHERE provider_event_id = $1", event_id)


async def _status(db, order_id):
    return await db.owner.fetchval("SELECT status FROM topup_orders WHERE id = $1", order_id)


async def test_sweep_credits_a_paid_order_in_its_window_once(world):
    db, orders, client, service, suffix, _events = world
    ours = {session for _id, session in orders.values()}

    first = await sweep.sweep_paypal_topups(db.pool, service=service)

    assert first["account_failures"] == 0 and first["paid"] >= 1
    read = [sid for sid in client.reads if sid in ours]
    assert sorted(read) == sorted([orders["A"][1], orders["D"][1]])
    assert await _status(db, orders["A"][0]) == "paid"
    event = f"paypal:capture:CAP-A-{suffix}"
    assert await _ledger_rows(db, event) == 1

    client.reads.clear()
    await sweep.sweep_paypal_topups(db.pool, service=service)
    assert orders["A"][1] not in client.reads
    assert await _ledger_rows(db, event) == 1


async def test_sweep_review_is_counted_by_the_health_alert(world):
    db, orders, _client, service, suffix, events = world
    before = await db.owner.fetchval(_ALERT_COUNT)

    counts = await sweep.sweep_paypal_topups(db.pool, service=service)

    assert counts["reviews"] >= 1
    assert await _status(db, orders["D"][0]) == "pending"
    assert await _ledger_rows(db, f"paypal:capture:CAP-D-{suffix}") == 0
    state = await db.owner.fetchval(
        "SELECT state FROM paypal_webhook_events WHERE event_id = $1", events[0])
    assert state == "needs_review"
    assert await db.owner.fetchval(_ALERT_COUNT) == before + 1


async def test_sweep_and_a_direct_settle_at_the_same_moment_credit_once(payg_db):  # noqa: F811
    db = payg_db
    suffix = uuid4().hex[:8]
    session_id = f"ORDER-A-{suffix}"
    order_id = await _insert(
        db, db.tenants["subscriber"], "paypal", "pending", timedelta(minutes=12), session_id)
    orders = {"A": (order_id, session_id), "D": (uuid4(), f"ORDER-NONE-{suffix}")}
    client = FakePayPal(orders, suffix)
    service_one = PayPalTopupService(db.pool, client=client)
    service_two = PayPalTopupService(db.pool, client=client)

    await asyncio.gather(
        sweep.sweep_paypal_topups(db.pool, service=service_one),
        service_two.settle_paypal_order(paypal_order_id=session_id),
    )

    assert await _status(db, order_id) == "paid"
    assert await _ledger_rows(db, f"paypal:capture:CAP-A-{suffix}") == 1
