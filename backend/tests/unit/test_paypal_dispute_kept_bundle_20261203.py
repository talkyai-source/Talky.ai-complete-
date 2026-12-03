"""A PayPal dispute that ends with the money kept: the bundle gets back what the reversal took.

The fakes run the service's real control flow (``PayPalTopupService.reverse_capture`` with
kind ``dispute_kept``). What they cannot prove is what PostgreSQL enforces (row lock, the unique
``provider_event_id``): the real-database file ``test_paypal_dispute_end_bundle_pg.py`` does.
"""
from __future__ import annotations

import copy
from uuid import uuid4

import pytest

from app.domain.services import paypal_topups as pt
from app.domain.services.paypal_client import PayPalError
from tests.unit import test_paypal_topups as tt

topup_env = tt.env  # the shared fixture, under the name pytest registers it by

K = "paypal:dispute-kept:D1:C1"
CLAIM = "paypal:dispute:D1:C1"


class KeptConn(tt.FakeConn):
    """The shared fake plus the four statements of the kept path."""

    async def fetchrow(self, sql, *args):
        if sql == pt._Q_KEPT_ORDER:
            self.store["sql"].append(sql)
            row = self.store["orders"].get(args[0])
            if row is None or row["tenant_id"] != args[1]:
                return None
            if "status_at_lock" in self.store:
                row["status"] = self.store["status_at_lock"]
            return copy.deepcopy(row)
        return await super().fetchrow(sql, *args)

    async def fetchval(self, sql, *args):
        self.store["sql"].append(sql)
        ledger = self.store.setdefault("ledger", [])
        if sql == pt._Q_KEPT_REVERSAL:
            self.store["reversal_args"] = args
            for entry in ledger:
                if (entry["order_id"] == args[0] and entry["tenant_id"] == args[1]
                        and entry["kind"] == "dispute" and entry["key"] == args[2]):
                    return "ledger-row"
            return None
        if sql == pt._Q_KEPT_INSERT:
            if args[5] in {entry["key"] for entry in ledger}:
                return None
            ledger.append(dict(tenant_id=args[0], order_id=args[1], kind="adjustment",
                               minutes=args[2], amount=args[3], key=args[5]))
            return "new-row"
        raise AssertionError(f"unexpected SQL: {sql}")

    async def execute(self, sql, *args):
        if sql == pt._Q_KEPT_PAID:
            self.store["sql"].append(sql)
            row = self.store["orders"].get(args[0])
            if row is not None and row["tenant_id"] == args[1] and row["status"] == "disputed":
                row["status"] = "paid"
                return "UPDATE 1"
            return "UPDATE 0"
        return await super().execute(sql, *args)


@pytest.fixture
def kept(topup_env, monkeypatch):
    monkeypatch.setattr(tt, "FakeConn", KeptConn)
    svc, client, topups, store = topup_env
    return svc, client, store


def seed(store, client, *, status="disputed", reversed_before=True):
    order = tt.add_order(store, status=status, payment=tt.CAPTURE)
    client.capture_object = {"id": tt.CAPTURE, "status": "COMPLETED", "custom_id": order["id"]}
    if reversed_before:
        store.setdefault("ledger", []).append(
            dict(tenant_id=order["tenant_id"], order_id=order["id"], kind="dispute", minutes=-100,
                 amount=-1000, key=CLAIM))
    return order


async def kept_call(svc, claim=None, reversal=CLAIM):
    return await svc.reverse_capture(
        capture_id=tt.CAPTURE, kind="dispute_kept", event_id=K, claim_event_id=claim,
        reversal_event_id=reversal)


def adjustments(store):
    return [e for e in store.get("ledger", []) if e["kind"] == "adjustment"]


def review_ids(store):
    return sorted(store.get("review_rows", {}))


async def test_kept_restores_a_disputed_order_once(kept):
    svc, client, store = kept
    order = seed(store, client)
    assert await kept_call(svc) == "restored"
    assert order["status"] == "paid"
    rows = adjustments(store)
    assert len(rows) == 1 and rows[0]["key"] == K and rows[0]["minutes"] == 100 and rows[0]["amount"] == 1000
    assert await kept_call(svc) == "already"
    assert len(adjustments(store)) == 1


@pytest.mark.parametrize("claim", [CLAIM + "-x", None])
async def test_kept_on_a_paid_order_claims_the_reversal_key_only_when_given(kept, claim):
    svc, client, store = kept
    seed(store, client, status="paid", reversed_before=False)
    assert await kept_call(svc, claim) == "already"
    rows = adjustments(store)
    if claim is None:
        assert rows == []
    else:
        assert len(rows) == 1 and rows[0]["key"] == claim and rows[0]["minutes"] == 0
    assert "get_capture" not in client.names()


async def test_kept_on_a_refunded_order_is_already_and_never_asks_paypal(kept):
    svc, client, store = kept
    seed(store, client, status="refunded")
    assert await kept_call(svc, CLAIM) == "already"
    assert adjustments(store) == [] and "get_capture" not in client.names()


@pytest.mark.parametrize("state", ["REFUNDED", "PARTIALLY_REFUNDED", "PENDING", None])
async def test_kept_with_a_capture_not_completed_is_one_review_row(kept, state):
    svc, client, store = kept
    order = seed(store, client)
    client.capture_object = {"id": tt.CAPTURE, "status": state, "custom_id": order["id"]}
    assert await kept_call(svc) == "review"
    assert adjustments(store) == [] and order["status"] == "disputed"
    key = f"local:review:{order['id']}:dispute_kept_capture_{state}"
    assert review_ids(store) == [key]
    assert store["review_rows"][key]["order_id"] == order["id"]


async def test_kept_with_another_orders_custom_id_is_review(kept):
    svc, client, store = kept
    order = seed(store, client)
    client.capture_object = {"id": tt.CAPTURE, "status": "COMPLETED", "custom_id": str(uuid4())}
    assert await kept_call(svc) == "review"
    assert adjustments(store) == [] and order["status"] == "disputed"
    assert review_ids(store) == [f"local:review:{order['id']}:dispute_kept_custom_id_mismatch"]


@pytest.mark.parametrize("status", ["pending", "failed", "cancelled"])
async def test_kept_on_an_unpaid_order_is_review(kept, status):
    svc, client, store = kept
    order = seed(store, client, status=status, reversed_before=False)
    assert await kept_call(svc, CLAIM) == "review"
    assert adjustments(store) == [] and order["status"] == status
    assert review_ids(store) == [f"local:review:{order['id']}:dispute_kept_on_{status}"]


async def test_kept_order_changed_under_the_lock_is_review(kept):
    svc, client, store = kept
    order = seed(store, client, status="paid", reversed_before=False)
    store["status_at_lock"] = "disputed"
    assert await kept_call(svc, CLAIM) == "review"
    assert adjustments(store) == []
    assert review_ids(store) == [f"local:review:{order['id']}:dispute_kept_changed_disputed"]


async def test_kept_gives_nothing_back_when_another_reversal_took_the_minutes(kept):
    svc, client, store = kept
    order = seed(store, client, reversed_before=False)
    store.setdefault("ledger", []).append(dict(tenant_id=order["tenant_id"], order_id=order["id"], kind="dispute",
                                minutes=-100, amount=-1000, key="paypal:reversal:EVT-9"))
    assert await kept_call(svc) == "review"
    assert adjustments(store) == [] and order["status"] == "disputed"
    assert review_ids(store) == [f"local:review:{order['id']}:dispute_kept_other_reversal"]
    assert store["review_rows"][review_ids(store)[0]]["order_id"] == order["id"]


async def test_kept_without_a_reversal_key_gives_nothing_back(kept):
    svc, client, store = kept
    order = seed(store, client)
    assert await kept_call(svc, reversal=None) == "review"
    assert adjustments(store) == [] and order["status"] == "disputed"
    assert review_ids(store) == [f"local:review:{order['id']}:dispute_kept_other_reversal"]


async def test_kept_unknown_capture_is_unknown(kept):
    svc, client, store = kept
    seed(store, client)
    answer = await svc.reverse_capture(capture_id="CAP-none0001", kind="dispute_kept", event_id=K)
    assert answer == "unknown" and adjustments(store) == []


async def test_kept_paypal_error_propagates_and_writes_nothing(kept):
    svc, client, store = kept
    order = seed(store, client)

    async def boom(capture_id):
        raise PayPalError(status=503, retryable=True)

    client.get_capture = boom
    with pytest.raises(PayPalError):
        await kept_call(svc)
    assert adjustments(store) == [] and order["status"] == "disputed"
    assert store.get("review_rows", {}) == {}


async def test_kept_statements_name_the_tenant(kept):
    svc, client, store = kept
    order = seed(store, client)
    assert await kept_call(svc) == "restored"
    after_lookup = store["sql"][1:]
    assert after_lookup
    for sql in after_lookup:
        # the insert names the tenant as its first column and first bound value
        assert "tenant_id = $" in sql or sql == pt._Q_KEPT_INSERT, sql
    assert store["acquired"][-1] == order["tenant_id"] == tt.TENANT
    assert "provider_event_id = $3" in pt._Q_KEPT_REVERSAL
    assert store["reversal_args"][2] == CLAIM
