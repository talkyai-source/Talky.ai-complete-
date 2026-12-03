"""A missing Stripe notification must be repaired through the verified ledger path."""
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import asyncpg
import pytest
import stripe

from app.domain.services import stripe_topup_sweep as sweep


@pytest.fixture
def world(monkeypatch):
    tenant, order = uuid4(), uuid4()
    w = SimpleNamespace(
        tenant=tenant, order=order, as_of=datetime.now(UTC), billing=SimpleNamespace(billing_mode="test"),
        handler_outcome="paid", status="pending", rows=[], reviews={}, reads=[], sessions=[],
        claim_result="UPDATE 1",
    )
    w.row = {"id": order, "provider_session_id": "cs_test_demo", "price_cents": 2500,
             "currency": "GBP", "age": timedelta(minutes=62)}
    w.rows = [w.row]

    @asynccontextmanager
    async def acquire(pool, scope):
        async def fetch(sql, *params):
            w.reads.append((scope, sql, params))
            if sql == sweep.Q_ACCOUNTS:
                assert scope is None
                return [{"id": tenant}]
            assert sql == sweep.Q_DUE and scope == tenant
            return w.rows[:params[2]]

        async def execute(sql, *params):
            if sql == sweep.Q_CLAIM_OVERDUE:
                assert scope == tenant and params == (order, tenant, "cs_test_demo", w.as_of)
                return w.claim_result
            assert scope is None
            if sql == sweep.Q_REVIEW:
                if params[0] in w.reviews:
                    return "INSERT 0 0"
                w.reviews[params[0]] = params
                return "INSERT 0 1"
            assert sql.startswith("SET LOCAL")

        async def fetchval(sql, *params):
            assert sql == sweep.Q_STATUS and scope is None
            assert params == (order, tenant, "cs_test_demo")
            return w.status
        yield SimpleNamespace(fetch=fetch, execute=execute, fetchval=fetchval)

    async def apply(conn, billing, event_type, data, event_id):
        w.sessions.append((event_type, data, event_id))
        if isinstance(w.handler_outcome, Exception):
            raise w.handler_outcome
        w.status = w.handler_outcome
        return {"status": "deferred" if w.status == "pending" else "handled", "tenant_id": str(tenant)}

    monkeypatch.setattr(sweep, "acquire_with_tenant", acquire)
    monkeypatch.setattr(sweep, "apply_topup_event", apply)
    return w


async def run(w, **kwargs):
    return await sweep.sweep_stripe_topups(object(), billing=w.billing, as_of=w.as_of, **kwargs)


async def test_verified_handler_receives_only_durable_session_identity_in_selected_mode(world):
    result = await run(world)
    assert result["paid"] == 1
    assert world.sessions == [("checkout.session.completed", {"id": "cs_test_demo"}, "stripe-sweep:cs_test_demo")]
    assert world.reads[-1] == (world.tenant, sweep.Q_DUE,
                               (world.tenant, list(sweep.WINDOW_BUCKETS), 50, "cs_test_", world.as_of))
    assert not world.reviews


@pytest.mark.parametrize("mode", ["disabled", "mock", "unconfigured"])
async def test_other_modes_never_read_orders(world, mode):
    world.billing.billing_mode = mode
    assert (await run(world))["stopped"] == "not_configured"
    assert not world.reads and not world.sessions


async def test_already_closed_and_expired_orders_do_not_trigger_a_review(world):
    world.status = "refunded"
    await run(world)
    assert not world.sessions
    world.status = "pending"
    world.handler_outcome = "cancelled"
    assert (await run(world))["cancelled"] == 1
    assert not world.reviews


@pytest.mark.parametrize("outcome,expected", [
    ("pending", "sweep_not_settled"),
    (sweep.BillingTopupReviewRequired("charge_order_terms_mismatch"), "charge_order_terms_mismatch"),
    (ValueError("synthetic private text"), "sweep_error"),
])
async def test_stale_orders_create_one_review_without_exposing_errors(world, outcome, expected, caplog):
    import json

    world.handler_outcome = outcome
    assert (await run(world))["reviews"] == 0
    world.row["age"] = timedelta(hours=25)
    assert (await run(world))["reviews"] == 1
    assert (await run(world))["reviews"] == 0
    identity = f"local:stripe:topup:{world.order}:{expected}"
    _, payload, mode, rule, tenant, order, session = world.reviews[identity]
    obj = json.loads(payload)["data"]["object"]
    assert (mode, rule, tenant, order, session) == ("test", expected, world.tenant, world.order, "cs_test_demo")
    assert obj["metadata"] == {"purpose": "minute_topup", "tenant_id": str(tenant), "order_id": str(order)}
    assert obj["amount_total"] == 2500 and obj["currency"] == "gbp"
    assert "synthetic private text" not in caplog.text


@pytest.mark.parametrize("exc,key", [(sweep.BillingTopupBusy(), "busy"), (asyncpg.InterfaceError("closed"), "errors"),
                                     (sweep.DatabasePoolTimeoutError(), "errors")])
async def test_local_contention_leaves_no_review(world, exc, key):
    world.handler_outcome = exc
    world.row["age"] = timedelta(hours=72)
    counts = await run(world)
    assert counts[key] == 1 and counts["unreachable"] == 0 and not world.reviews


@pytest.mark.parametrize("exc", [TimeoutError(), stripe.APIConnectionError("synthetic"),
                                 stripe.AuthenticationError("synthetic")])
async def test_provider_outage_stops_after_three_reads(world, exc):
    world.rows *= 7
    world.row["age"] = timedelta(days=7)
    world.handler_outcome = exc
    counts = await run(world)
    assert counts["stopped"] == "stripe_unreachable" and counts["checked"] == counts["unreachable"] == 3
    assert not world.reviews


async def test_configured_budget_caps_the_queries(world):
    world.rows *= 5
    world.handler_outcome = "pending"
    counts = await run(world, limit=2)
    assert counts["checked"] == 2 and counts["stopped"] == "run_limit"


async def test_mismatched_tenant_response_aborts_the_transaction(monkeypatch, world):
    monkeypatch.setattr(sweep, "apply_topup_event", AsyncMock(return_value={"status": "handled", "tenant_id": str(uuid4())}))
    with pytest.raises(sweep.BillingTopupReviewRequired, match="session_order_terms_mismatch"):
        await sweep._finish(object(), world.billing, world.tenant, world.row)


async def test_full_page_resumes_from_its_last_account(monkeypatch):
    first_page = [{"id": uuid4()} for _ in range(500)]
    last = uuid4()
    fetch = AsyncMock(side_effect=[first_page, [{"id": last}]])

    @asynccontextmanager
    async def acquire(pool, tenant):
        assert tenant is None
        yield SimpleNamespace(fetch=fetch)

    monkeypatch.setattr(sweep, "acquire_with_tenant", acquire)
    assert await sweep._account_ids(object()) == [r["id"] for r in first_page] + [last]
    assert [call.args for call in fetch.await_args_list] == [
        (sweep.Q_ACCOUNTS, None, 500), (sweep.Q_ACCOUNTS, first_page[-1]["id"], 500),
    ]


async def test_default_service_uses_billing_configuration_before_querying_accounts(monkeypatch, world):
    monkeypatch.setenv("STRIPE_BILLING_DISABLED", "true")
    result = await sweep.sweep_stripe_topups(object())
    assert result["stopped"] == "not_configured" and result["checked"] == 0
    assert not world.reads and not world.sessions


@pytest.mark.parametrize("discovery,reason,errors", [
    ([], "no_accounts", 0), (sweep.DatabasePoolTimeoutError("private detail"), "accounts_unavailable", 1),
])
async def test_empty_inventory_is_distinct_from_failed_inventory(monkeypatch, world, caplog, discovery, reason, errors):
    lookup = AsyncMock(return_value=discovery) if isinstance(discovery, list) else AsyncMock(side_effect=discovery)
    monkeypatch.setattr(sweep, "_account_ids", lookup)
    result = await run(world)
    assert (result["stopped"], result["errors"], result["checked"]) == (reason, errors, 0)
    assert not world.sessions and not world.reviews and "private detail" not in caplog.text


async def test_failing_account_does_not_block_other_tenants_and_run_limit_is_global(monkeypatch, world):
    offline, untouched = uuid4(), uuid4()
    world.as_of = datetime.fromtimestamp(0, UTC)
    monkeypatch.setattr(sweep, "_account_ids", AsyncMock(return_value=[offline, world.tenant, untouched]))
    acquire = sweep.acquire_with_tenant
    scopes = []

    @asynccontextmanager
    async def acquire_with_failure(pool, tenant):
        scopes.append(tenant)
        if tenant == offline:
            raise asyncpg.InterfaceError("connection lost")
        async with acquire(pool, tenant) as conn:
            yield conn

    monkeypatch.setattr(sweep, "acquire_with_tenant", acquire_with_failure)
    result = await run(world, limit=1)
    assert result["paid"] == 1 and result["account_failures"] == 1 and result["accounts"] == 2
    assert result["stopped"] == "run_limit" and untouched not in scopes


async def test_another_workers_overdue_claim_skips_provider_and_staff_side_effects(world):
    world.row["age"] = timedelta(days=14)
    world.claim_result = "UPDATE 0"
    result = await run(world)
    assert result["checked"] == 1 and result["errors"] == result["paid"] == result["reviews"] == 0
    assert not world.sessions and not world.reviews


async def test_configured_account_with_no_due_orders_finishes_normally(world):
    world.rows = []
    result = await run(world)
    assert (result["accounts"], result["checked"], result["stopped"]) == (1, 0, "none")
    assert not world.sessions and not world.reviews


async def test_failed_staff_review_is_reported_and_retried_without_claiming_success(monkeypatch, world, caplog):
    world.handler_outcome = "pending"
    world.row["age"] = timedelta(hours=25)
    record = AsyncMock(side_effect=[asyncpg.InterfaceError("private detail"), True])
    monkeypatch.setattr(sweep, "_record_review", record)
    first = await run(world)
    second = await run(world)
    assert (first["errors"], first["reviews"], first["unreachable"]) == (1, 0, 0)
    assert second["reviews"] == 1 and record.await_count == 2 and second["errors"] == 0
    assert "stripe_topup_sweep_review_not_recorded" in caplog.text and "private detail" not in caplog.text
