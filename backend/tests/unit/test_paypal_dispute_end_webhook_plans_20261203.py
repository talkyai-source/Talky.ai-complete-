"""A closed PayPal dispute (CUSTOMER.DISPUTE.RESOLVED): the webhook side and the plan side.

No database, no network. The webhook tests use the fake service of test_paypal_webhooks.py (the bundle
side, PayPalTopupService.reverse_capture(kind="dispute_kept"), has its own tests); the plan tests use the
fake database of test_paypal_subscriptions.py.
"""
from __future__ import annotations

import copy

import pytest

from app.domain.services import paypal_subscriptions as ps
from tests.unit import test_paypal_subscriptions as tps
from tests.unit import test_paypal_webhooks as tw

world = tw.world  # fixtures are found by attribute name
plan_env = tps.env

ORDER, SALE = tw.ORDER, tw.SALE
ESCALATED = "CHARGEBACK"


def resolved(*ids, outcome="RESOLVED_SELLER_FAVOUR", stage=ESCALATED, status="RESOLVED"):
    res = tw.dispute(*ids, stage=stage)
    if status is not None:
        res["status"] = status
    if outcome is not None:
        res["dispute_outcome"] = {"outcome_code": outcome}
    return res


async def resolve(world, resource, event_id="WH-EVT-1"):
    return await tw.run(world, tw.body("CUSTOMER.DISPUTE.RESOLVED", resource, event_id=event_id,
                                       resource_type="dispute"))


# -- webhook -------------------------------------------------------------------------------


async def test_resolved_seller_favour_restores_with_the_dispute_keys(world):
    world.svc.reverse_answers = "restored"
    assert await resolve(world, resolved("C1")) == {"status": "completed"}
    assert world.svc.reversed == [dict(
        capture_id="C1", kind="dispute_kept", event_id="paypal:dispute-kept:PP-D-1:C1",
        reversal_event_id="paypal:dispute:PP-D-1:C1", claim_event_id="paypal:dispute:PP-D-1:C1")]
    assert tw.row(world)["detail"] == "dispute_closed_restored"


async def test_resolved_cancelled_by_buyer_at_inquiry_restores_without_a_claim(world):
    world.svc.reverse_answers = "already"
    res = resolved("C1", outcome="CANCELED_BY_BUYER", stage="INQUIRY")
    assert await resolve(world, res) == {"status": "completed"}
    assert world.svc.reversed == [dict(
        capture_id="C1", kind="dispute_kept", event_id="paypal:dispute-kept:PP-D-1:C1",
        reversal_event_id="paypal:dispute:PP-D-1:C1")]
    assert tw.row(world)["detail"] == "dispute_closed_nothing_taken"


@pytest.mark.parametrize("stage", [None, "INQUIRY"])
async def test_resolved_kept_before_escalation_passes_the_reversal_key_but_no_claim(world, stage):
    world.svc.reverse_answers = "already"
    assert await resolve(world, resolved("C1", stage=stage)) == {"status": "completed"}
    assert world.svc.reversed == [dict(
        capture_id="C1", kind="dispute_kept", event_id="paypal:dispute-kept:PP-D-1:C1",
        reversal_event_id="paypal:dispute:PP-D-1:C1")]


@pytest.mark.parametrize("stage", [None, "INQUIRY"])
async def test_customer_won_before_escalation_is_one_review_with_the_order(world, stage):
    res = resolved(tw.CAPTURE, outcome="RESOLVED_BUYER_FAVOUR", stage=stage)
    assert await resolve(world, res) == {"status": "needs_review"}
    assert tw.row(world)["detail"] == "dispute_closed_unclear" and tw.row(world)["order_id"] == ORDER
    assert world.svc.reversed == [] and world.plans.ended == []


@pytest.mark.parametrize("stage", [None, "INQUIRY"])
async def test_customer_won_before_escalation_on_a_plan_payment_is_one_unclear_review(world, stage):
    world.plans.owned = {SALE}
    res = resolved(SALE, outcome="RESOLVED_BUYER_FAVOUR", stage=stage)
    assert await resolve(world, res) == {"status": "needs_review"}
    assert world.plans.ended == [dict(
        transaction_id=SALE, kind="dispute_unclear", event_id=f"paypal:plan-dispute:PP-D-1:{SALE}")]
    assert world.svc.reversed == [] and tw.row(world)["order_id"] is None


async def test_resolved_kept_on_a_plan_payment_asks_the_plan_side(world):
    world.svc.reverse_answers = "unknown"
    world.plans.end_answer = "review"
    assert await resolve(world, resolved("C1")) == {"status": "needs_review"}
    assert world.plans.ended == [dict(
        transaction_id="C1", kind="dispute_kept", event_id="paypal:plan-dispute:PP-D-1:C1")]
    assert tw.row(world)["detail"] == "dispute_closed_review"


async def test_resolved_buyer_favour_reverses_with_the_escalation_key(world):
    world.svc.reverse_answers = "already"
    assert await resolve(world, resolved("C1", outcome="RESOLVED_BUYER_FAVOUR")) == {"status": "completed"}
    assert world.svc.reversed == [dict(
        capture_id="C1", kind="dispute", event_id="paypal:dispute:PP-D-1:C1")]
    assert tw.row(world)["detail"] == "dispute_closed_lost"


async def test_resolved_buyer_favour_on_a_plan_payment_uses_dispute_lost(world):
    world.svc.reverse_answers = "unknown"
    world.plans.end_answer = "ended"
    assert await resolve(world, resolved("C1", outcome="RESOLVED_BUYER_FAVOUR")) == {"status": "completed"}
    assert world.plans.ended == [dict(
        transaction_id="C1", kind="dispute_lost", event_id="paypal:plan-dispute:PP-D-1:C1")]


@pytest.mark.parametrize("res", [
    resolved(tw.CAPTURE, outcome="RESOLVED_WITH_PAYOUT"),
    resolved(tw.CAPTURE, outcome="DENIED"),
    resolved(tw.CAPTURE, outcome="ACCEPTED"),
    resolved(tw.CAPTURE, outcome="NONE"),
    resolved(tw.CAPTURE, outcome="X_NEW"),
    resolved(tw.CAPTURE, outcome=None),
    resolved(tw.CAPTURE, outcome=5),
    resolved(tw.CAPTURE, status="UNDER_REVIEW"),
])
async def test_resolved_with_an_outcome_we_cannot_act_on_is_one_review_with_the_order(world, res):
    assert await resolve(world, res) == {"status": "needs_review"}
    assert tw.row(world)["detail"] == "dispute_closed_unclear"
    assert tw.row(world)["order_id"] == ORDER
    assert world.svc.reversed == [] and world.plans.ended == []


async def test_resolved_unclear_on_a_plan_payment_writes_the_plan_review(world):
    world.plans.owned = {SALE}
    assert await resolve(world, resolved(SALE, outcome="RESOLVED_WITH_PAYOUT")) == {"status": "needs_review"}
    assert world.plans.ended == [dict(
        transaction_id=SALE, kind="dispute_unclear", event_id=f"paypal:plan-dispute:PP-D-1:{SALE}")]
    assert tw.row(world)["detail"] == "dispute_closed_unclear" and tw.row(world)["order_id"] is None
    assert world.svc.reversed == []


async def test_resolved_unclear_on_a_foreign_payment_is_ignored(world):
    assert await resolve(world, resolved("OTHER", outcome="NONE")) == {"status": "ignored"}
    assert world.plans.ended == []


async def test_resolved_twice_with_the_same_event_id_calls_the_service_once(world):
    world.svc.reverse_answers = "restored"
    assert await resolve(world, resolved("C1")) == {"status": "completed"}
    assert await resolve(world, resolved("C1")) == {"status": "duplicate"}
    assert len(world.svc.reversed) == 1


@pytest.mark.parametrize("answers,state,detail", [
    (["restored", "review"], "needs_review", "dispute_closed_review"),
    (["restored", "already"], "completed", "dispute_closed_restored"),
    (["already", "already"], "completed", "dispute_closed_nothing_taken"),
    (["unknown"], "ignored", "not_our_order"),
])
async def test_resolved_answers_combine(world, answers, state, detail):
    world.svc.reverse_answers = list(answers)
    world.plans.end_answer = "not_ours"
    ids = [f"C{i}" for i in range(len(answers))]
    assert await resolve(world, resolved(*ids)) == {"status": state}
    assert tw.row(world)["detail"] == detail


async def test_resolved_without_transactions_is_ignored(world):
    assert await resolve(world, resolved()) == {"status": "ignored"}
    assert tw.row(world)["detail"] == "no_transactions"


async def test_resolved_lost_review_keeps_its_own_detail(world):
    world.svc.reverse_answers = "review"
    assert await resolve(world, resolved("C1", outcome="RESOLVED_BUYER_FAVOUR")) == {"status": "needs_review"}
    assert tw.row(world)["detail"] == "dispute_closed_lost"


@pytest.mark.parametrize("res,expected", [
    ({"status": "RESOLVED", "dispute_outcome": {"outcome_code": "RESOLVED_SELLER_FAVOUR"}}, "RESOLVED_SELLER_FAVOUR"),
    ({"dispute_outcome": {"outcome_code": "CANCELED_BY_BUYER"}}, "CANCELED_BY_BUYER"),
    ({"status": "OPEN", "dispute_outcome": {"outcome_code": "RESOLVED_SELLER_FAVOUR"}}, None),
    ({"dispute_outcome": "x"}, None), ({}, None), ({"dispute_outcome": {"outcome_code": 3}}, None),
])
def test_resolved_outcome_reads_only_a_closed_dispute(res, expected):
    from app.domain.services import paypal_webhooks as pw
    assert pw._resolved_outcome(res) == expected


# -- plans ---------------------------------------------------------------------------------


def snapshot(env, row, tid):
    return copy.deepcopy((env.store["tenants"], env.store["subs"][row["id"]], env.store["payments"][tid]))


async def test_plan_kept_after_a_reversal_writes_one_review_and_changes_nothing(plan_env):
    env = plan_env
    row = tps.add_active(env)
    tid = await tps.seed_payment(env, row)
    assert await env.svc.end_for_reversal(transaction_id=tid, kind="dispute", event_id="e1") == "ended"
    before, calls = snapshot(env, row, tid), list(env.client.calls)
    assert await env.svc.end_for_reversal(transaction_id=tid, kind="dispute_kept", event_id="e2") == "review"
    assert snapshot(env, row, tid) == before and env.client.calls == calls
    key = f"local:review:plan:{row['id']}:plan_dispute_kept"
    assert env.store["reviews"][key]["attempts"] == 1
    await env.svc.end_for_reversal(transaction_id=tid, kind="dispute_kept", event_id="e3")
    assert env.store["reviews"][key]["attempts"] == 2


async def test_plan_kept_without_a_reversal_is_untouched(plan_env):
    env = plan_env
    row = tps.add_active(env)
    tid = await tps.seed_payment(env, row)
    before = snapshot(env, row, tid)
    assert await env.svc.end_for_reversal(transaction_id=tid, kind="dispute_kept", event_id="e1") == "untouched"
    assert snapshot(env, row, tid) == before and env.store["reviews"] == {}
    assert env.client.calls == []


async def test_plan_lost_after_a_reversal_is_already_and_writes_nothing(plan_env):
    env = plan_env
    row = tps.add_active(env)
    tid = await tps.seed_payment(env, row)
    await env.svc.end_for_reversal(transaction_id=tid, kind="dispute", event_id="e1")
    before, calls, reviews = snapshot(env, row, tid), list(env.client.calls), copy.deepcopy(env.store["reviews"])
    assert await env.svc.end_for_reversal(transaction_id=tid, kind="dispute_lost", event_id="e2") == "already"
    assert snapshot(env, row, tid) == before and env.client.calls == calls
    assert env.store["reviews"] == reviews


async def test_plan_lost_without_a_reversal_ends_the_plan_now(plan_env):
    env = plan_env
    row = tps.add_active(env)
    tid = await tps.seed_payment(env, row)
    assert await env.svc.end_for_reversal(transaction_id=tid, kind="dispute_lost", event_id="e1") == "ended"
    assert env.store["payments"][tid]["status"] == "reversed"
    assert env.store["tenants"][tps.TENANT]["subscription_status"] == "cancelled"
    assert f"local:review:plan:{row['id']}:dispute" in env.store["reviews"]


@pytest.mark.parametrize("reversed_first", [False, True])
async def test_plan_unclear_always_reviews_and_changes_nothing(plan_env, reversed_first):
    env = plan_env
    row = tps.add_active(env)
    tid = await tps.seed_payment(env, row)
    if reversed_first:
        await env.svc.end_for_reversal(transaction_id=tid, kind="dispute", event_id="e1")
    before, calls = snapshot(env, row, tid), list(env.client.calls)
    assert await env.svc.end_for_reversal(transaction_id=tid, kind="dispute_unclear", event_id="e2") == "review"
    assert snapshot(env, row, tid) == before and env.client.calls == calls
    assert f"local:review:plan:{row['id']}:plan_dispute_unclear" in env.store["reviews"]


async def test_plan_kept_keeps_a_staff_suspension(plan_env):
    env = plan_env
    row = tps.add_active(env)
    env.store["tenants"][tps.TENANT]["subscription_status"] = "suspended"
    tid = await tps.seed_payment(env, row)
    env.store["payments"][tid]["status"] = "reversed"
    before = copy.deepcopy(env.store["tenants"])
    assert await env.svc.end_for_reversal(transaction_id=tid, kind="dispute_kept", event_id="e1") == "review"
    assert env.store["tenants"] == before
    assert env.store["tenants"][tps.TENANT]["subscription_status"] == "suspended"


async def test_dispute_end_kinds_are_accepted_and_refund_is_still_refused(plan_env):
    env = plan_env
    assert ps._DISPUTE_END_KINDS == ("dispute_kept", "dispute_lost", "dispute_unclear")
    for kind in ps._DISPUTE_END_KINDS:
        assert await env.svc.end_for_reversal(transaction_id="nope", kind=kind, event_id="e") == "not_ours"
    with pytest.raises(ValueError):
        await env.svc.end_for_reversal(transaction_id="x", kind="refund", event_id="e1")


async def test_the_new_plan_statement_names_the_tenant():
    assert "tenant_id = $2" in ps._Q_PAYMENT_STATUS
