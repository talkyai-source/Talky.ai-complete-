from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domain.services import stripe_plan_disputes as plans
from app.domain.services.billing_state_events import BillingStateReviewRequired
from app.domain.services.payment_reviews import reason_text


def context(status):
    subscription = {"id": "sub_test", "livemode": False, "status": "active", "customer": "cus_test", "metadata": {}}
    dispute = {"id": "dp_test", "livemode": False, "status": status, "charge": "ch_test"}
    invoice = {"id": "in_test", "livemode": False, "customer": "cus_test", "subscription": "sub_test"}
    charge = {"id": "ch_test", "livemode": False, "invoice": "in_test", "customer": "cus_test"}
    objects = {"Subscription": subscription, "Dispute": dispute, "Invoice": invoice, "Charge": charge}
    calls = []

    async def call(kind, method, identity, **kwargs):
        assert identity == objects[kind]["id"]
        if method != "retrieve":
            assert kind == "Subscription"
            calls.append((method, kwargs))
            if method == "update":
                subscription.update(cancel_at_period_end=True, metadata=kwargs["metadata"])
            elif method == "cancel":
                subscription["status"] = "canceled"
            else:
                pytest.fail(method)
        return dict(objects[kind])

    billing = SimpleNamespace(billing_mode="test", _stripe_call=call)
    return SimpleNamespace(billing=billing, conn=AsyncMock(), sub=subscription, dispute=dispute,
                           invoice=invoice, charge=charge, writes=calls)


async def run(ctx, step, previous=None):
    return await plans._provider_step(ctx.conn, ctx.billing, "sub_test", "cus_test", "dp_test", step, previous or {})


async def test_open_then_lost_dispute_stops_renewal_then_cancels_once():
    ctx = context("needs_response")
    assert await run(ctx, "open") == ("renewal_stopped", "plan_dispute_open")
    assert await run(ctx, "open") == ("renewal_stopped", "plan_dispute_open")
    ctx.dispute["status"] = "lost"
    assert await run(ctx, "lost") == ("cancelled", "plan_dispute_lost")
    assert await run(ctx, "lost") == ("ended", "plan_dispute_lost")
    assert [w[0] for w in ctx.writes] == ["update", "cancel"]
    assert ctx.writes[0][1]["idempotency_key"] == "dispute-stop-renewal:dp_test"
    assert ctx.writes[1][1]["invoice_now"] is False and ctx.writes[1][1]["prorate"] is False


async def test_customer_cancellation_is_preserved_after_a_win():
    ctx = context("under_review")
    ctx.sub.update(cancel_at=1700123456, current_period_start=1700000000, current_period_end=1700220000)
    assert await run(ctx, "open") == ("renewal_off", "plan_dispute_open")
    ctx.dispute["status"] = "won"
    assert await run(ctx, "won") == ("unchanged", None)
    assert ctx.writes == []


async def test_won_after_remote_success_and_local_crash_restores_no_subscription():
    ctx = context("under_review")
    await run(ctx, "open")
    ctx.dispute["status"] = "won"
    assert await run(ctx, "won") == ("renewal_stopped", "plan_dispute_won_renewal_off")
    assert len(ctx.writes) == 1


@pytest.mark.parametrize("resource,key,value", [
    ("sub", "livemode", True), ("sub", "customer", "other"), ("dispute", "status", "won"),
    ("dispute", "livemode", True), ("charge", "customer", "other"),
    ("invoice", "subscription", "sub_replacement"), ("invoice", "customer", "other"),
])
async def test_other_owners_subscriptions_modes_and_stale_events_cannot_cancel(resource, key, value):
    ctx = context("lost")
    getattr(ctx, resource)[key] = value
    with pytest.raises(BillingStateReviewRequired):
        await run(ctx, "lost")
    assert ctx.writes == []


async def test_failed_cancellation_leaves_retryable_step_and_staff_review():
    ctx = context("lost")
    ctx.conn.fetchrow.return_value = {"stripe_customer_id": "cus_test",
                                      "metadata": {"dispute": {"id": "dp_test", "status": "lost"}}}
    call = ctx.billing._stripe_call
    async def timeout(resource, method, identity, **kwargs):
        if method == "cancel":
            raise TimeoutError
        return await call(resource, method, identity, **kwargs)
    ctx.billing._stripe_call = timeout
    assert await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test") == "unreachable"
    (request,) = ctx.conn.execute.await_args_list
    assert request.args[0] == plans._Q_REVIEW and request.args[4] == "plan_dispute_lost_failed" and request.args[-1] is True
    ctx.billing._stripe_call = call
    ctx.conn.execute.return_value = "UPDATE 1"
    assert await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test") == "lost"


async def test_other_mode_skips_all_work():
    assert (await plans.stop_disputed_plans(None, billing=SimpleNamespace(billing_mode="mock")))["stopped"] == "not_configured"


@pytest.mark.parametrize("code,words", [
    ("partial_refund_requires_allocation_policy", "part"),
    ("credit_not_confirmed", "minutes"),
    ("plan_dispute_lost", "ended"),
    ("plan_dispute_lost_failed", "again"),
    ("plan_dispute_binding_review", "renewal"),
    ("plan_dispute_won_renewal_off", "renewal"),
    ("sweep_not_settled", "checkout"),
])
def test_review_explains_the_financial_outcome(code, words):
    message = reason_text("stripe", "needs_review", code)
    assert words in message.lower()

async def test_cancellation_after_next_renewal_still_stops_next_charge():
    ctx = context("needs_response")
    ctx.sub.update(cancel_at=1900, items={"data": [{"current_period_start": 1200, "current_period_end": 1500}]})
    assert await run(ctx, "open") == ("renewal_stopped", "plan_dispute_open")
    assert [method for method, _ in ctx.writes] == ["update"]


async def test_uncertain_custom_cancellation_date_cannot_be_extended():
    ctx = context("needs_response")
    ctx.sub["cancel_at"] = 1700123456
    with pytest.raises(BillingStateReviewRequired):
        await run(ctx, "open")
    assert ctx.writes == []
