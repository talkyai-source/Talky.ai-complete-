"""Exercise the recorded subscription, worker locks, and review rows with synthetic Stripe only."""

import json
from types import SimpleNamespace

import pytest

from app.core.db_utils import acquire_with_tenant
from app.domain.services import stripe_plan_disputes as plans
from app.domain.services.payment_reviews import list_payment_reviews
from tests.integration.test_billing_checkout import checkout_db  # noqa: F401
from tests.integration.test_billing_price_options import billing_db  # noqa: F401
from tests.integration.test_billing_state_events import _apply, _paid, state_db  # noqa: F401
from tests.integration.test_plan_end_pg import _dispute

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("final", ["won", "lost"])
async def test_open_failed_retry_then_terminal_dispute(state_db, final):
    f = state_db
    tenant = f.tenants[0]
    _, sub, session, invoice = await _paid(f)
    await _apply(f, "invoice.paid", invoice)
    dispute = await _dispute(f, invoice, session)
    await _apply(f, "charge.dispute.created", dispute)
    writes = []

    async def provider(kind, method, identity, **kwargs):
        if method == "retrieve":
            return await f.billing._stripe_call(kind, method, identity)
        assert kind == "Subscription" and identity == sub["id"]
        writes.append(method)
        if len(writes) == 1:
            raise TimeoutError
        if method == "update":
            sub["metadata"].update(kwargs["metadata"])
            sub["cancel_at_period_end"] = True
        elif method == "cancel":
            sub["status"] = "canceled"
        else:
            pytest.fail(method)
        return sub

    billing = SimpleNamespace(_stripe_call=provider, billing_mode="test")
    async def apply_step():
        async with acquire_with_tenant(f.service_pool, None) as conn:
            return await plans._apply(conn, billing, tenant, sub["id"])

    assert await apply_step() == "unreachable"
    assert await apply_step() == "open"
    assert await apply_step() == "changed"
    async with acquire_with_tenant(f.pool, None) as conn:
        due = await conn.fetch(plans._Q_DUE, tenant, 5, "slot")
        assert not due
        rows = await list_payment_reviews(conn)
        review = next(i for i in rows["items"] if i["provider_reference"] == dispute["id"] and i["reason_code"] == "plan_dispute_open")
        assert review["tenant_id"] == str(tenant) and review["kind"] == "plan"
    f.objects[("Dispute", dispute["id"])]["status"] = final
    await _apply(f, "charge.dispute.closed", dispute)
    assert await apply_step() == final
    assert await apply_step() == "changed"
    assert writes == ["update", "update"] + (["cancel"] if final == "lost" else [])
    async with acquire_with_tenant(f.pool, None) as conn:
        metadata = await conn.fetchval("SELECT metadata FROM subscriptions WHERE tenant_id=$1 AND stripe_subscription_id=$2",
                                       tenant, sub["id"])
        if isinstance(metadata, str):
            metadata = json.loads(metadata)
        assert metadata["dispute_stop"]["done"] == final

@pytest.mark.parametrize("sequence,expected_status", [
    (("a-open", "a-lost", "b-open", "b-won"), "lost"),
    (("a-open", "b-open", "b-lost", "a-won"), "lost"),
    (("a-open", "b-open", "a-won", "b-won"), "won"),
])
async def test_overlapping_invoice_disputes_keep_unresolved_holds_and_review(state_db, sequence, expected_status):
    from copy import deepcopy

    f = state_db
    tenant = f.tenants[0]
    _, sub, session, invoice_a = await _paid(f)
    await _apply(f, "invoice.paid", invoice_a)
    invoice_b = deepcopy(invoice_a)
    invoice_b["id"] += "_renewal"
    for line in invoice_b["lines"]["data"]:
        line["invoice"] = invoice_b["id"]
        line["id"] += "_renewal"
    f.objects[("Invoice", invoice_b["id"])] = invoice_b
    await _apply(f, "invoice.paid", invoice_b)
    disputes = {"a": await _dispute(f, invoice_a, session), "b": await _dispute(f, invoice_b, session)}
    for index, transition in enumerate(sequence):
        which, status = transition.split("-")
        notice = disputes[which]
        f.objects[("Dispute", notice["id"])]["status"] = "needs_response" if status == "open" else status
        await _apply(f, "charge.dispute.created" if status == "open" else "charge.dispute.closed", notice)
        async with acquire_with_tenant(f.pool, None) as conn:
            assert await conn.fetchval("SELECT subscription_status FROM tenants WHERE id=$1", tenant) == (
                "active" if expected_status == "won" and index == len(sequence) - 1 else "suspended")
    async with acquire_with_tenant(f.pool, None) as conn:
        primary = await conn.fetchval(
            "SELECT metadata->'dispute' FROM subscriptions WHERE tenant_id=$1 AND stripe_subscription_id=$2",
            tenant, sub["id"])
        primary = json.loads(primary) if isinstance(primary, str) else primary
        assert primary["status"] == expected_status
        if expected_status == "lost":
            lost = next(transition[0] for transition in sequence if transition.endswith("-lost"))
            assert primary["id"] == disputes[lost]["id"]
            assert await conn.fetch(plans._Q_DUE, tenant, 5, "worker")
        assert await conn.fetchval(
            "SELECT count(*) FROM processed_webhook_events WHERE tenant_id=$1 AND last_error_code='plan_dispute_overlap'",
            tenant) >= 1
