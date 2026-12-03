"""A PayPal dispute that ends with the money kept, against a migrated PostgreSQL (bundle side).

Runs the real ``PayPalTopupService.reverse_capture`` (kinds ``dispute`` and ``dispute_kept``) as a
restricted NOSUPERUSER NOBYPASSRLS role. Proves what the unit fakes cannot: the order row lock, the
unique ``provider_event_id``, the meter reading the restored minutes, and the review list showing the
account and the price. PayPal itself is a small fake that answers only the capture read.
"""
from __future__ import annotations

import asyncio
from datetime import timedelta
from uuid import uuid4

import pytest
import pytest_asyncio

from app.core.db_utils import acquire_with_tenant
from app.domain.services import payment_reviews as pr
from app.domain.services.minutes_quota import compute_minutes_status
from app.domain.services.paypal_topups import PayPalTopupService
from tests.integration.test_payg_pg import payg_db  # noqa: F401
from tests.integration.test_paypal_topup_sweep_pg import MINUTES, PRICE, _insert

pytestmark = pytest.mark.integration


class FakePayPal:
    """Answers get_capture only: the status is set by the test, custom_id is the order id."""

    def __init__(self):
        self.status = "COMPLETED"
        self.orders = {}  # capture id -> order id
        self.reads = []

    async def get_capture(self, capture_id):
        self.reads.append(capture_id)
        return {"id": capture_id, "status": self.status, "custom_id": self.orders.get(capture_id)}


@pytest_asyncio.fixture
async def world(payg_db, monkeypatch):  # noqa: F811 - imported pytest fixture
    monkeypatch.setenv("PAYPAL_ENV", "sandbox")
    db = payg_db
    client = FakePayPal()
    service = PayPalTopupService(db.pool, client=client)
    order_ids = []

    async def paid_order(tenant_name="subscriber"):
        suffix = uuid4().hex[:8]
        session_id = f"ORDER-K-{suffix}"
        capture_id = f"CAP-K-{suffix}"
        tenant = db.tenants[tenant_name]
        order_id = await _insert(db, tenant, "paypal", "pending", timedelta(0), session_id)
        order_ids.append(order_id)
        client.orders[capture_id] = str(order_id)
        assert await db.service.credit_paid_order(
            session_id=session_id, event_id=f"paypal:capture:{capture_id}", payment_id=capture_id)
        return order_id, capture_id, tenant

    try:
        yield db, service, client, paid_order
    finally:
        for order_id in order_ids:
            await db.owner.execute(
                "DELETE FROM paypal_webhook_events WHERE event_id LIKE $1", f"local:review:{order_id}:%")


def _kept_ref(dispute, capture):
    return f"paypal:dispute-kept:{dispute}:{capture}"


def _lost_ref(dispute, capture):
    return f"paypal:dispute:{dispute}:{capture}"


async def _status(db, order_id):
    return await db.owner.fetchval("SELECT status FROM topup_orders WHERE id = $1", order_id)


async def _ledger(db, order_id):
    rows = await db.owner.fetch(
        "SELECT kind, minutes_delta, amount_cents, provider_event_id FROM billing_ledger WHERE order_id = $1",
        order_id)
    return [dict(r) for r in rows]


async def _rows_with(db, event_id):
    return await db.owner.fetchval(
        "SELECT count(*) FROM billing_ledger WHERE provider_event_id = $1", event_id)


async def _allocated(db, tenant):
    async with acquire_with_tenant(db.pool, str(tenant)) as conn:
        return (await compute_minutes_status(conn, str(tenant))).allocated


async def test_kept_gives_the_minutes_back_once_and_the_meter_sees_them(world):
    db, service, _client, paid_order = world
    order_id, capture, tenant = await paid_order()
    before = await _allocated(db, tenant)
    assert await service.reverse_capture(
        capture_id=capture, kind="dispute", event_id=_lost_ref("D1", capture)) == "reversed"
    assert await _status(db, order_id) == "disputed"
    assert await _allocated(db, tenant) != before

    ref = _kept_ref("D1", capture)
    assert await service.reverse_capture(capture_id=capture, kind="dispute_kept", event_id=ref,
        reversal_event_id=_lost_ref("D1", capture)) == "restored"

    assert await _status(db, order_id) == "paid"
    rows = await _ledger(db, order_id)
    assert sorted(r["minutes_delta"] for r in rows) == [-MINUTES, MINUTES, MINUTES]
    restored = [r for r in rows if r["provider_event_id"] == ref]
    assert len(restored) == 1 and restored[0]["kind"] == "adjustment"
    assert restored[0]["minutes_delta"] == MINUTES and restored[0]["amount_cents"] == PRICE
    assert await _allocated(db, tenant) == before

    assert await service.reverse_capture(capture_id=capture, kind="dispute_kept", event_id=ref,
        reversal_event_id=_lost_ref("D1", capture)) == "already"
    assert await _rows_with(db, ref) == 1


async def test_kept_twice_at_the_same_moment_restores_once(world):
    db, service, _client, paid_order = world
    order_id, capture, _tenant = await paid_order()
    await service.reverse_capture(capture_id=capture, kind="dispute", event_id=_lost_ref("D2", capture))
    ref = _kept_ref("D2", capture)

    answers = await asyncio.gather(
        service.reverse_capture(capture_id=capture, kind="dispute_kept", event_id=ref,
        reversal_event_id=_lost_ref("D2", capture)),
        service.reverse_capture(capture_id=capture, kind="dispute_kept", event_id=ref,
        reversal_event_id=_lost_ref("D2", capture)),
    )

    assert sorted(answers) == ["already", "restored"]
    assert await _rows_with(db, ref) == 1
    assert await _status(db, order_id) == "paid"


async def test_kept_with_a_capture_refunded_during_the_dispute_gives_nothing_back(world):
    db, service, client, paid_order = world
    order_id, capture, tenant = await paid_order()
    await service.reverse_capture(capture_id=capture, kind="dispute", event_id=_lost_ref("D6", capture))
    client.status = "REFUNDED"
    ref = _kept_ref("D6", capture)

    assert await service.reverse_capture(capture_id=capture, kind="dispute_kept", event_id=ref,
        reversal_event_id=_lost_ref("D6", capture)) == "review"

    assert await _status(db, order_id) == "disputed"
    assert await _rows_with(db, ref) == 0
    event = f"local:review:{order_id}:dispute_kept_capture_REFUNDED"
    row = await db.owner.fetchrow(
        "SELECT state, order_id FROM paypal_webhook_events WHERE event_id = $1", event)
    assert row["state"] == "needs_review" and row["order_id"] == order_id
    async with acquire_with_tenant(db.pool, None) as conn:
        listed = await pr.list_payment_reviews(conn)
    item = {i["event_id"]: i for i in listed["items"]}[event]
    assert item["tenant_id"] == str(tenant) and item["amount_minor"] == PRICE and item["kind"] == "minutes"


async def test_kept_after_another_reversal_gives_nothing_back(world):
    db, service, _client, paid_order = world
    order_id, capture, tenant = await paid_order()
    other = f"paypal:reversal:EVT-{uuid4().hex[:8]}"
    assert await service.reverse_capture(capture_id=capture, kind="dispute", event_id=other) == "reversed"
    before = await _ledger(db, order_id)
    ref = _kept_ref("D9", capture)

    answer = await service.reverse_capture(
        capture_id=capture, kind="dispute_kept", event_id=ref, reversal_event_id=_lost_ref("D9", capture))

    assert answer == "review"
    assert await _ledger(db, order_id) == before
    assert len(before) == 2 and sum(1 for r in before if r["kind"] == "dispute") == 1
    assert await _status(db, order_id) == "disputed"
    event = f"local:review:{order_id}:dispute_kept_other_reversal"
    row = await db.owner.fetchrow(
        "SELECT state, order_id FROM paypal_webhook_events WHERE event_id = $1", event)
    assert row["state"] == "needs_review" and row["order_id"] == order_id
    async with acquire_with_tenant(db.pool, None) as conn:
        listed = await pr.list_payment_reviews(conn)
    item = {i["event_id"]: i for i in listed["items"]}[event]
    assert item["tenant_id"] == str(tenant) and item["amount_minor"] == PRICE and item["kind"] == "minutes"


async def test_a_late_reversal_after_a_kept_escalated_dispute_takes_nothing(world):
    db, service, _client, paid_order = world
    order_id, capture, _tenant = await paid_order()
    claim = _lost_ref("D7", capture)

    answer = await service.reverse_capture(
        capture_id=capture, kind="dispute_kept", event_id=_kept_ref("D7", capture), claim_event_id=claim,
        reversal_event_id=claim)
    assert answer == "already"
    assert await service.reverse_capture(capture_id=capture, kind="dispute", event_id=claim) == "review"

    assert await _status(db, order_id) == "paid"
    rows = await _ledger(db, order_id)
    assert sum(r["minutes_delta"] for r in rows) == MINUTES


async def test_kept_never_touches_a_staff_suspended_account(world):
    db, service, _client, paid_order = world
    order_id, capture, tenant = await paid_order("suspended")
    await service.reverse_capture(capture_id=capture, kind="dispute", event_id=_lost_ref("D8", capture))
    await db.owner.execute(
        "UPDATE tenants SET staff_suspended_at = clock_timestamp(), staff_suspended_by = $2::uuid WHERE id = $1",
        tenant, db.users["staff"])
    before = dict(await db.owner.fetchrow("SELECT * FROM tenants WHERE id = $1", tenant))

    assert await service.reverse_capture(
        capture_id=capture, kind="dispute_kept", event_id=_kept_ref("D8", capture),
        reversal_event_id=_lost_ref("D8", capture)) == "restored"

    after = dict(await db.owner.fetchrow("SELECT * FROM tenants WHERE id = $1", tenant))
    assert after == before
    assert await _status(db, order_id) == "paid"
