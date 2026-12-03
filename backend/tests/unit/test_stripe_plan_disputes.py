from contextlib import asynccontextmanager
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


class SweepDatabase:
    """Model platform account discovery and tenant-scoped candidate reads separately."""

    def __init__(self, accounts, due):
        self.accounts = accounts
        self.due = due
        self.cursors = []
        self.queries = []
        self.attempts = []

    @asynccontextmanager
    async def acquire(self, pool, scope):
        assert pool is self

        async def fetch(sql, *args):
            if sql == plans._Q_ACCOUNTS:
                assert scope is None
                cursor, = args
                self.cursors.append(cursor)
                if isinstance(self.accounts, Exception):
                    raise self.accounts
                start = 0 if cursor is None else self.accounts.index(cursor) + 1
                return [{"id": tenant} for tenant in self.accounts[start:start + 500]]
            assert sql == plans._Q_DUE
            tenant, limit, slot = args
            assert tenant == scope
            self.queries.append((tenant, limit, slot))
            orders = self.due.get(tenant, [])
            if isinstance(orders, Exception):
                raise orders
            return [{"stripe_subscription_id": sub} for sub in orders[:limit]]

        yield SimpleNamespace(fetch=fetch, scope=scope)

    def install(self, monkeypatch, outcomes, slot=0):
        monkeypatch.setattr(plans, "acquire_with_tenant", self.acquire)
        monkeypatch.setattr(plans, "time", SimpleNamespace(time=lambda: slot * 300))

        async def apply(conn, billing, tenant, subscription):
            assert conn.scope is None and subscription in self.due[tenant]
            self.attempts.append((tenant, subscription))
            result = outcomes[subscription]
            if isinstance(result, Exception):
                raise result
            return result

        monkeypatch.setattr(plans, "_apply", apply)


async def test_account_pages_rotate_and_only_the_remaining_budget_is_requested(monkeypatch):
    tenants = [f"tenant-{i:04d}" for i in range(501)]
    first, second = tenants[-1], tenants[0]
    db = SweepDatabase(tenants, {first: ["sub_a"], second: ["sub_b", "sub_excess"]})
    db.install(monkeypatch, {"sub_a": "open", "sub_b": "lost"}, slot=500)
    stats = await plans.stop_disputed_plans(db, billing=SimpleNamespace(billing_mode="test"), limit=2)
    assert db.cursors == [None, tenants[499]]
    assert db.queries == [(first, 2, "500"), (second, 1, "500")]
    assert db.attempts == [(first, "sub_a"), (second, "sub_b")]
    assert (stats["checked"], stats["open"], stats["lost"], stats["stopped"]) == (2, 1, 1, "run_limit")


async def test_database_and_lock_failures_leave_other_accounts_processable(monkeypatch):
    db = SweepDatabase(["unreadable", "busy", "vendor", "healthy"], {
        "unreadable": ConnectionError(), "busy": ["sub_a"], "vendor": ["sub_b"], "healthy": ["sub_c"],
    })
    db.install(monkeypatch, {"sub_a": plans.BillingStateBusy(), "sub_b": RuntimeError(), "sub_c": "won"})
    stats = await plans.stop_disputed_plans(db, billing=SimpleNamespace(billing_mode="test"))
    assert db.attempts == [("busy", "sub_a"), ("vendor", "sub_b"), ("healthy", "sub_c")]
    assert (stats["account_failures"], stats["busy"], stats["errors"], stats["won"], stats["checked"]) == (1, 1, 1, 1, 3)


async def test_provider_outage_stops_before_fourth_financial_operation(monkeypatch):
    db = SweepDatabase(["a", "b"], {"a": ["s1", "s2"], "b": ["s3", "s4"]})
    db.install(monkeypatch, {"s1": "unreachable", "s2": "unreachable", "s3": "unreachable"})
    stats = await plans.stop_disputed_plans(db, billing=SimpleNamespace(billing_mode="test"))
    assert db.attempts == [("a", "s1"), ("a", "s2"), ("b", "s3")]
    assert (stats["stopped"], stats["checked"], stats["unreachable"]) == ("stripe_unreachable", 3, 3)


@pytest.mark.parametrize("accounts,reason,failures", [([], "no_accounts", 0), (ConnectionError(), "none", 1)])
async def test_empty_or_unavailable_directory_never_touches_stripe(monkeypatch, accounts, reason, failures):
    db = SweepDatabase(accounts, {})
    db.install(monkeypatch, {})
    stats = await plans.stop_disputed_plans(db, billing=SimpleNamespace(billing_mode="test"))
    assert stats["stopped"] == reason and stats["account_failures"] == failures
    assert not db.queries and not db.attempts


@pytest.mark.parametrize("row", [
    None, {"metadata": {"dispute": {"id": "dp_test", "status": "closed"}}},
    {"metadata": {"dispute": {"id": "dp_test", "status": "lost"},
                  "dispute_stop": {"dispute_id": "dp_test", "done": "lost"}}},
])
async def test_candidate_that_changed_before_lock_never_contacts_provider(row):
    ctx = context("lost")
    ctx.conn.fetchrow.return_value = row
    ctx.billing._stripe_call = AsyncMock()
    assert await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test") == "changed"
    ctx.billing._stripe_call.assert_not_awaited()
    ctx.conn.execute.assert_not_awaited()


async def test_lost_response_after_provider_cancellation_does_not_charge_or_cancel_twice():
    ctx = context("lost")
    ctx.conn.fetchrow.return_value = {"stripe_customer_id": "cus_test",
                                      "metadata": {"dispute": {"id": "dp_test", "status": "lost"}}}
    ctx.conn.execute.side_effect = [ConnectionError("transaction lost"), "UPDATE 1", "INSERT 0 1"]
    with pytest.raises(ConnectionError):
        await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test")
    assert ctx.sub["status"] == "canceled"
    assert await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test") == "lost"
    assert [method for method, _ in ctx.writes] == ["cancel"]
    assert [args.args[0] for args in ctx.conn.execute.await_args_list] == [
        plans._Q_MARK, plans._Q_MARK, plans._Q_REVIEW,
    ]


async def test_conflicting_final_update_cannot_publish_success_review():
    ctx = context("lost")
    ctx.conn.fetchrow.return_value = {"stripe_customer_id": "cus_test",
                                      "metadata": {"dispute": {"id": "dp_test", "status": "lost"}}}
    ctx.conn.execute.return_value = "UPDATE 0"
    assert await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test") == "changed"
    assert [args.args[0] for args in ctx.conn.execute.await_args_list] == [plans._Q_MARK]


@pytest.mark.parametrize("missing", ["charge", "invoice"])
async def test_missing_payment_chain_is_reviewed_without_cancelling(missing):
    ctx = context("lost")
    ctx.conn.fetchrow.return_value = {"stripe_customer_id": "cus_test",
                                      "metadata": {"dispute": {"id": "dp_test", "status": "lost"}}}
    if missing == "charge":
        ctx.dispute.pop("charge")
    else:
        # First read acquires the advisory lock. The second finds no recorded invoice.
        ctx.conn.fetchval.side_effect = [True, None]
    assert await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test") == "failed"
    ctx.conn.execute.assert_awaited_once()
    assert ctx.conn.execute.await_args.args[4] == "plan_dispute_binding_review"
    assert ctx.writes == []


async def test_malformed_custom_cancellation_time_is_never_extended():
    ctx = context("under_review")
    ctx.sub["cancel_at"] = True
    with pytest.raises(BillingStateReviewRequired, match="subscription_period_unavailable"):
        await run(ctx, "open")
    assert ctx.writes == []


async def test_worker_builds_billing_service_from_its_pool_when_none_is_supplied(monkeypatch):
    from app.core import postgres_adapter
    from app.domain.services import billing_service

    db = SweepDatabase([], {})
    db.install(monkeypatch, {})
    constructed = []
    def make_client(pool):
        assert pool is db
        return SimpleNamespace(pool=pool)

    def make_service(client):
        constructed.append(client.pool)
        return SimpleNamespace(billing_mode="test")

    monkeypatch.setattr(postgres_adapter, "PostgresClient", make_client)
    monkeypatch.setattr(billing_service, "BillingService", make_service)
    stats = await plans.stop_disputed_plans(db)
    assert constructed == [db] and stats["stopped"] == "no_accounts"


async def test_unconfirmed_provider_write_is_retried_against_authoritative_state():
    ctx = context("lost")
    call = ctx.billing._stripe_call

    async def bad_response(kind, method, identity, **kwargs):
        response = await call(kind, method, identity, **kwargs)
        if method == "cancel":
            response["id"] = "different_subscription"
        return response

    ctx.billing._stripe_call = bad_response
    with pytest.raises(RuntimeError, match="stripe_subscription_change_unconfirmed"):
        await run(ctx, "lost")
    assert await run(ctx, "lost") == ("ended", "plan_dispute_lost")
    assert [method for method, _ in ctx.writes] == ["cancel"]


async def test_won_dispute_with_renewal_still_enabled_needs_no_staff_action():
    ctx = context("won")
    ctx.conn.fetchrow.return_value = {"stripe_customer_id": "cus_test",
                                      "metadata": {"dispute": {"id": "dp_test", "status": "won"}}}
    ctx.conn.execute.return_value = "UPDATE 1"
    assert await plans._apply(ctx.conn, ctx.billing, "tenant", "sub_test") == "won"
    assert [args.args[0] for args in ctx.conn.execute.await_args_list] == [plans._Q_MARK]
    assert not ctx.writes
