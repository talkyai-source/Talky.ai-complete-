"""A closed PayPal dispute against a migrated PostgreSQL (CI only): the webhook and the plan side.

Bundles go through handle_paypal_webhook with the real services as a restricted NOSUPERUSER
NOBYPASSRLS role; plans go through the real PayPalSubscriptionService. PayPal is a small fake.
"""
from __future__ import annotations

import json
from datetime import timedelta
from uuid import uuid4

import pytest

from app.core.db_utils import acquire_with_tenant
from app.domain.services import payment_reviews as pr
from app.domain.services import paypal_webhooks as pw
from app.domain.services.paypal_subscriptions import PayPalSubscriptionService
from app.domain.services.paypal_topups import PayPalTopupService
from tests.integration.test_billing_price_options import billing_db  # noqa: F401
from tests.integration.test_paypal_subscriptions_pg import _activated, _row, pp_db  # noqa: F401
from tests.integration.test_paypal_subscriptions_pg import _tenant as _pp_tenant
from tests.integration.test_paypal_topup_sweep_pg import _insert
from tests.integration.test_payg_pg import payg_db  # noqa: F401

pytestmark = pytest.mark.integration

PRICE = 2500
MINUTES = 250
SIGNED = {"paypal-transmission-id": "tid-pg"}


class FakePayPal:
    """get_capture answers one capture; every notice is genuine."""

    def __init__(self):
        self.captures = {}
        self.reads = []

    async def get_capture(self, capture_id):
        self.reads.append(capture_id)
        return dict(self.captures[capture_id])

    async def verify_webhook_signature(self, **kw):
        return True


def _body(event_id, resource):
    return json.dumps({"id": event_id, "event_type": "CUSTOMER.DISPUTE.RESOLVED",
                       "resource_type": "dispute", "resource": resource}).encode()


async def _bundle(db, monkeypatch):
    """A paid, then disputed bundle order: (order id, capture id, dispute id, fake, service)."""
    monkeypatch.setenv("PAYPAL_ENV", "sandbox")
    monkeypatch.setenv("PAYPAL_WEBHOOK_ID", "wh-synthetic")
    suffix = uuid4().hex[:8]
    capture, dispute, session = f"CAP-K-{suffix}", f"PP-D-{suffix}", f"ORDER-K-{suffix}"
    order_id = await _insert(db, db.tenants["subscriber"], "paypal", "pending", timedelta(0), session)
    await db.service.credit_paid_order(
        session_id=session, event_id=f"paypal:capture:{capture}", payment_id=capture)
    fake = FakePayPal()
    fake.captures[capture] = {"id": capture, "status": "COMPLETED", "custom_id": str(order_id)}
    return order_id, capture, dispute, fake, PayPalTopupService(db.pool, client=fake)


async def _escalate(service, capture, dispute):
    reversal_key = "paypal:dispute:" + dispute + ":" + capture
    return await service.reverse_capture(capture_id=capture, kind="dispute", event_id=reversal_key)


def _resource(capture, dispute, outcome, stage="CHARGEBACK"):
    return {"dispute_id": dispute, "status": "RESOLVED", "dispute_life_cycle_stage": stage,
            "dispute_outcome": {"outcome_code": outcome},
            "disputed_transactions": [{"seller_transaction_id": capture}]}


async def _webhook(db, fake, service, event_id, resource):
    return await pw.handle_paypal_webhook(
        db.pool, headers=SIGNED, raw_body=_body(event_id, resource), client=fake, service=service,
        plans=PayPalSubscriptionService(db.pool, client=fake))


async def _ledger(db, order_id):
    rows = await db.owner.fetch(
        "SELECT kind, minutes_delta, amount_cents, provider_event_id FROM billing_ledger "
        "WHERE order_id = $1 ORDER BY provider_event_id", order_id)
    return [tuple(r.values()) for r in rows]


async def _receipt(db, event_id):
    return await db.owner.fetchrow(
        "SELECT state, detail, order_id FROM paypal_webhook_events WHERE event_id = $1", event_id)


async def _cleanup(db, order_id, events):
    await db.owner.execute("DELETE FROM paypal_webhook_events WHERE event_id = ANY($1::text[])", events)
    await db.owner.execute("DELETE FROM paypal_webhook_events WHERE event_id LIKE $1", f"local:review:{order_id}:%")


# -- bundles, through the webhook ------------------------------------------------------------


async def test_resolved_through_the_webhook_twice_restores_once(payg_db, monkeypatch):  # noqa: F811
    db = payg_db
    order_id, capture, dispute, fake, service = await _bundle(db, monkeypatch)
    suffix = dispute[-8:]
    first, second, third = f"WH-K1-{suffix}", f"WH-K2-{suffix}", f"WH-K3-{suffix}"
    try:
        assert await _escalate(service, capture, dispute) == "reversed"
        resource = _resource(capture, dispute, "RESOLVED_SELLER_FAVOUR")
        assert await _webhook(db, fake, service, first, resource) == {"status": "completed"}
        receipt = await _receipt(db, first)
        assert (receipt["state"], receipt["detail"]) == ("completed", "dispute_closed_restored")
        assert await db.owner.fetchval("SELECT status FROM topup_orders WHERE id = $1", order_id) == "paid"
        # The same notice again: answered as a duplicate, nothing runs.
        assert await _webhook(db, fake, service, first, resource) == {"status": "duplicate"}
        # A new notice for the same dispute: nothing left to give back.
        assert await _webhook(db, fake, service, second, resource) == {"status": "completed"}
        assert (await _receipt(db, second))["detail"] == "dispute_closed_nothing_taken"
        kept_key = "paypal:dispute-kept:" + dispute + ":" + capture
        rows = await _ledger(db, order_id)
        assert [r for r in rows if r[3] == kept_key] == [("adjustment", MINUTES, PRICE, kept_key)]
        assert sum(r[1] for r in rows) == MINUTES
        assert third not in {r[3] for r in rows}
    finally:
        await _cleanup(db, order_id, [first, second, third])


async def test_unclear_outcome_changes_nothing_and_shows_the_account(payg_db, monkeypatch):  # noqa: F811
    db = payg_db
    order_id, capture, dispute, fake, service = await _bundle(db, monkeypatch)
    event_id = f"WH-U1-{dispute[-8:]}"
    try:
        before = await _ledger(db, order_id)
        resource = _resource(capture, dispute, "RESOLVED_WITH_PAYOUT")
        assert await _webhook(db, fake, service, event_id, resource) == {"status": "needs_review"}
        receipt = await _receipt(db, event_id)
        assert (receipt["state"], receipt["detail"]) == ("needs_review", "dispute_closed_unclear")
        assert receipt["order_id"] == order_id
        async with acquire_with_tenant(db.pool, None) as conn:
            out = await pr.list_payment_reviews(conn)
        item = {i["event_id"]: i for i in out["items"]}[event_id]
        assert item["tenant_id"] == str(db.tenants["subscriber"])
        assert (item["kind"], item["amount_minor"]) == ("minutes", PRICE)
        assert await _ledger(db, order_id) == before
        assert await db.owner.fetchval("SELECT status FROM topup_orders WHERE id = $1", order_id) == "paid"
        assert fake.reads == []
    finally:
        await _cleanup(db, order_id, [event_id])


# -- plans -----------------------------------------------------------------------------------


async def _plan(fixture):
    rid, sid = await _activated(fixture)
    await fixture.svc.get_attempt(tenant_id=str(fixture.tenants[0]), request_id=str(rid))
    return rid, sid, "".join(["T", "-", "pg", sid[-8:]])


async def _payment_status(fixture, txn):
    async with acquire_with_tenant(fixture.pool, None) as conn:
        return await conn.fetchval(
            "SELECT status FROM paypal_subscription_payments WHERE paypal_transaction_id = $1", txn)


async def _review(fixture, rid, rule):
    async with acquire_with_tenant(fixture.pool, None) as conn:
        return await conn.fetchrow(
            "SELECT state, attempt_count FROM paypal_webhook_events WHERE event_id = $1",
            f"local:review:plan:{rid}:{rule}")


async def _state(fixture, rid, txn):
    return (await _pp_tenant(fixture), await _row(fixture, rid), await _payment_status(fixture, txn),
            list(fixture.client.calls))


async def test_plan_kept_after_an_escalation_leaves_one_review_and_changes_nothing(pp_db):  # noqa: F811
    fixture = pp_db
    rid, sid, txn = await _plan(fixture)
    assert await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute", event_id="e1") == "ended"
    before = await _state(fixture, rid, txn)
    assert before[2] == "reversed"
    assert await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute_kept", event_id="e2") == "review"
    assert await _state(fixture, rid, txn) == before
    review = await _review(fixture, rid, "plan_dispute_kept")
    assert (review["state"], review["attempt_count"]) == ("needs_review", 1)
    await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute_kept", event_id="e3")
    assert (await _review(fixture, rid, "plan_dispute_kept"))["attempt_count"] == 2
    async with acquire_with_tenant(fixture.pool, None) as conn:
        out = await pr.list_payment_reviews(conn)
    item = {i["event_id"]: i for i in out["items"]}[f"local:review:plan:{rid}:plan_dispute_kept"]
    assert item["kind"] == "plan" and item["amount_minor"] == 1900 and item["currency"] == "usd"
    assert item["tenant_id"] == str(fixture.tenants[0])


async def test_plan_kept_without_an_escalation_is_untouched(pp_db):  # noqa: F811
    fixture = pp_db
    rid, sid, txn = await _plan(fixture)
    before = await _state(fixture, rid, txn)
    assert await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute_kept", event_id="e1") == "untouched"
    assert await _state(fixture, rid, txn) == before
    assert await _review(fixture, rid, "plan_dispute_kept") is None


async def test_plan_lost_after_an_escalation_changes_nothing_more(pp_db):  # noqa: F811
    fixture = pp_db
    rid, sid, txn = await _plan(fixture)
    await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute", event_id="e1")
    before = await _state(fixture, rid, txn)
    seen = (await _review(fixture, rid, "dispute"))["attempt_count"]
    assert await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute_lost", event_id="e2") == "already"
    assert await _state(fixture, rid, txn) == before
    assert (await _review(fixture, rid, "dispute"))["attempt_count"] == seen


async def test_plan_kept_keeps_a_staff_suspension(pp_db):  # noqa: F811
    fixture = pp_db
    rid, sid, txn = await _plan(fixture)
    async with acquire_with_tenant(fixture.pool, None) as conn:
        await conn.execute(
            "UPDATE tenants SET subscription_status = 'suspended', staff_suspended_at = NOW() WHERE id = $1",
            fixture.tenants[0])
    await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute", event_id="e1")
    before = await _state(fixture, rid, txn)
    assert before[0]["subscription_status"] == "suspended"
    assert await fixture.svc.end_for_reversal(transaction_id=txn, kind="dispute_kept", event_id="e2") == "review"
    assert await _state(fixture, rid, txn) == before
    async with acquire_with_tenant(fixture.pool, None) as conn:
        assert await conn.fetchval(
            "SELECT staff_suspended_at IS NOT NULL FROM tenants WHERE id = $1", fixture.tenants[0]) is True


# -- customer won, and a kept close after another reversal -----------------------------------


async def test_customer_won_after_escalation_on_a_paid_order_reverses_now(payg_db, monkeypatch):  # noqa: F811
    db = payg_db
    order_id, capture, dispute, fake, service = await _bundle(db, monkeypatch)
    event_id = f"WH-L1-{dispute[-8:]}"
    try:
        resource = _resource(capture, dispute, "RESOLVED_BUYER_FAVOUR", stage="CHARGEBACK")
        assert await _webhook(db, fake, service, event_id, resource) == {"status": "completed"}
        receipt = await _receipt(db, event_id)
        assert (receipt["state"], receipt["detail"]) == ("completed", "dispute_closed_lost")
        assert await db.owner.fetchval("SELECT status FROM topup_orders WHERE id = $1", order_id) == "disputed"
        reversal_key = "paypal:dispute:" + dispute + ":" + capture
        rows = [r for r in await _ledger(db, order_id) if r[0] == "dispute"]
        assert len(rows) == 1 and rows[0][3] == reversal_key
    finally:
        await _cleanup(db, order_id, [event_id])


async def test_customer_won_at_the_inquiry_stage_changes_nothing_and_is_one_review(payg_db, monkeypatch):  # noqa: F811
    db = payg_db
    order_id, capture, dispute, fake, service = await _bundle(db, monkeypatch)
    event_id = f"WH-L2-{dispute[-8:]}"
    try:
        before = await _ledger(db, order_id)
        resource = _resource(capture, dispute, "RESOLVED_BUYER_FAVOUR", stage="INQUIRY")
        assert await _webhook(db, fake, service, event_id, resource) == {"status": "needs_review"}
        receipt = await _receipt(db, event_id)
        assert (receipt["state"], receipt["detail"]) == ("needs_review", "dispute_closed_unclear")
        assert receipt["order_id"] == order_id
        assert await db.owner.fetchval("SELECT status FROM topup_orders WHERE id = $1", order_id) == "paid"
        assert await _ledger(db, order_id) == before
        async with acquire_with_tenant(db.pool, None) as conn:
            out = await pr.list_payment_reviews(conn)
        item = {i["event_id"]: i for i in out["items"]}[event_id]
        assert item["tenant_id"] == str(db.tenants["subscriber"])
        assert (item["kind"], item["amount_minor"]) == ("minutes", PRICE)
    finally:
        await _cleanup(db, order_id, [event_id])


async def test_kept_close_restores_nothing_when_another_reversal_took_the_minutes(payg_db, monkeypatch):  # noqa: F811
    db = payg_db
    order_id, capture, dispute, fake, service = await _bundle(db, monkeypatch)
    event_id = f"WH-K9-{dispute[-8:]}"
    try:
        other_key = "paypal:reversal:WH-OTHER-" + dispute[-8:]
        assert await service.reverse_capture(capture_id=capture, kind="dispute", event_id=other_key) == "reversed"
        before = await _ledger(db, order_id)
        resource = _resource(capture, dispute, "RESOLVED_SELLER_FAVOUR")
        assert await _webhook(db, fake, service, event_id, resource) == {"status": "needs_review"}
        receipt = await _receipt(db, event_id)
        assert (receipt["state"], receipt["detail"]) == ("needs_review", "dispute_closed_review")
        assert await db.owner.fetchval("SELECT status FROM topup_orders WHERE id = $1", order_id) == "disputed"
        assert await _ledger(db, order_id) == before
        assert not [r for r in before if r[0] == "adjustment"]
        local = await _receipt(db, f"local:review:{order_id}:dispute_kept_other_reversal")
        assert local["state"] == "needs_review" and local["order_id"] == order_id
    finally:
        await _cleanup(db, order_id, [event_id])
