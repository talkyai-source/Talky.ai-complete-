"""The PayPal bundles sweep: which orders it reads, what it does with each answer, and its limits.

No database and no network: fakes stand in for the connection and the service.
"""
from __future__ import annotations

import logging
import runpy
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import UUID

import pytest

from app.domain.services import paypal_topup_sweep as sweep
from app.domain.services.paypal_client import PayPalError, PayPalNotConfigured
from app.domain.services.paypal_topups import CaptureOutcome, PayPalTopupError

BACKEND = Path(__file__).resolve().parents[2]
T_A, T_B, T_C = (UUID(int=n) for n in (1, 2, 3))


def _oid(n: int) -> UUID:
    return UUID(int=(0xABCDEF << 64) + n)


class World:
    def __init__(self):
        self.tenants = {}          # tenant id -> list of due rows
        self.acquired = []         # tenant given to each acquire
        self.statements = []       # (tenant, sql, args)
        self.broken_tenants = set()
        self.accounts_broken = False
        self.script = {}           # paypal id -> outcome, or an exception to raise
        self.calls = []
        self.reviews = []

    def add(self, tenant, n, age_minutes, outcome=None):
        sid = f"ORDER-{n}"
        self.tenants.setdefault(tenant, []).append(
            {"id": _oid(n), "provider_session_id": sid, "age": timedelta(minutes=age_minutes)})
        if outcome is not None:
            self.script[sid] = outcome
        return sid


class FakeConn:
    def __init__(self, world, tenant):
        self.world, self.tenant = world, tenant

    async def fetch(self, sql, *args):
        self.world.statements.append((self.tenant, sql, args))
        if sql == sweep.Q_ACCOUNTS:
            if self.world.accounts_broken:
                raise RuntimeError("accounts down")
            cursor, limit = args
            ids = sorted(self.world.tenants)
            return [{"id": t} for t in ids if cursor is None or t > cursor][:limit]
        if sql == sweep.Q_DUE:
            if self.tenant in self.world.broken_tenants:
                raise RuntimeError("tenant read down")
            tenant, _buckets, limit, _as_of = args
            return list(self.world.tenants.get(tenant, []))[:limit]
        raise AssertionError("unexpected statement")


class FakeService:
    def __init__(self, world):
        self.world = world

    async def settle_paypal_order(self, *, paypal_order_id):
        self.world.calls.append(paypal_order_id)
        result = self.world.script.get(paypal_order_id, CaptureOutcome("x", "not_approved", None))
        if isinstance(result, BaseException):
            raise result
        return result

    async def _record_review(self, order, rule):
        self.world.reviews.append((order["id"], order["provider_session_id"], rule))


@pytest.fixture
def world(monkeypatch):
    w = World()

    @asynccontextmanager
    async def fake_acquire(pool, tenant_id):
        w.acquired.append(tenant_id)
        yield FakeConn(w, tenant_id)

    monkeypatch.setattr(sweep, "acquire_with_tenant", fake_acquire)
    return w


async def run(w, **kwargs):
    return await sweep.sweep_paypal_topups(object(), service=FakeService(w), **kwargs)


def outcome(status):
    return CaptureOutcome("x", status, None)


async def test_a_paid_order_is_settled_and_logged_as_a_wait(world, caplog):
    sid = world.add(T_A, 1, 12, outcome("paid"))
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert world.calls == [sid]
    assert counts["checked"] == 1 and counts["paid"] == 1 and counts["stopped"] == "none"
    paid = [r for r in caplog.records if r.getMessage().startswith("paypal_topup_sweep_paid")]
    assert len(paid) == 1 and paid[0].levelno == logging.WARNING
    assert f"order={str(_oid(1))[:8]}" in paid[0].getMessage()
    assert str(_oid(1)) not in caplog.text


async def test_each_account_is_read_with_its_own_id(world):
    world.add(T_A, 1, 12)
    world.add(T_B, 2, 12)
    await run(world)
    due = [(t, a) for t, sql, a in world.statements if sql == sweep.Q_DUE]
    assert sorted(t for t, _ in due) == [T_A, T_B]
    assert all(t == a[0] for t, a in due)
    accounts = [t for t, sql, _ in world.statements if sql == sweep.Q_ACCOUNTS]
    assert accounts and all(t is None for t in accounts)


async def test_pending_under_an_hour_only_warns(world, caplog):
    world.add(T_A, 1, 12, outcome("pending"))
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert counts["pending"] == 1 and counts["reviews"] == 0 and world.reviews == []
    assert "paypal_topup_sweep_pending" in caplog.text


async def test_pending_after_an_hour_is_recorded_for_review(world, caplog):
    world.add(T_A, 1, 61, outcome("pending"))
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert counts["pending"] == 1 and counts["reviews"] == 1
    assert world.reviews == [(_oid(1), "ORDER-1", "capture_pending")]
    assert "paypal_topup_sweep_review" in caplog.text and "rule=capture_pending" in caplog.text


async def test_a_review_from_settle_is_recorded_with_its_rule(world):
    world.add(T_A, 1, 12, PayPalTopupError("review", "amount_mismatch"))
    counts = await run(world)
    assert counts["reviews"] == 1
    assert world.reviews == [(_oid(1), "ORDER-1", "amount_mismatch")]


async def test_not_approved_and_declined_record_nothing(world):
    world.add(T_A, 1, 12, outcome("not_approved"))
    world.add(T_A, 2, 12, outcome("failed"))
    counts = await run(world)
    assert counts["checked"] == 2 and counts["declined"] == 1 and counts["not_approved"] == 1
    assert counts["reviews"] == 0 and world.reviews == []


async def test_three_unreachable_answers_stop_the_pass(world):
    for n in range(1, 6):
        world.add(T_A, n, 12, PayPalError(status=503, name="DOWN", retryable=True))
    counts = await run(world)
    assert len(world.calls) == 3
    assert counts["unreadable"] == 3 and counts["stopped"] == "paypal_unreachable"


async def test_not_found_answers_do_not_stop_the_pass(world):
    for n in range(1, 6):
        world.add(T_A, n, 12, PayPalError(status=404, name="RESOURCE_NOT_FOUND", retryable=False))
    counts = await run(world)
    assert len(world.calls) == 5
    assert counts["unreadable"] == 5 and counts["stopped"] == "none"


async def test_not_configured_ends_the_pass_at_once(world):
    world.add(T_A, 1, 12, PayPalNotConfigured("no setup"))
    world.add(T_A, 2, 12)
    counts = await run(world)
    assert len(world.calls) == 1 and counts["stopped"] == "not_configured"


async def test_an_unexpected_error_is_reviewed_only_after_an_hour(world, caplog):
    marker = "".join(["leak", "-", "marker", "-", "text"])
    world.add(T_A, 1, 12, RuntimeError(marker))
    world.add(T_A, 2, 61, RuntimeError(marker))
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert counts["errors"] == 2 and counts["reviews"] == 1
    assert world.reviews == [(_oid(2), "ORDER-2", "sweep_settle_error")]
    assert "error=RuntimeError" in caplog.text
    assert marker not in caplog.text


async def test_one_failing_account_does_not_stop_the_others(world, caplog):
    world.add(T_A, 1, 12)
    world.add(T_B, 2, 12, outcome("paid"))
    world.broken_tenants.add(T_A)
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert counts["account_failures"] == 1 and counts["paid"] == 1
    assert "paypal_topup_sweep_account_failed" in caplog.text
    assert "tenant read down" not in caplog.text


async def test_the_run_limit_bounds_paypal_reads(world):
    for n in range(60):
        world.add(T_A, n, 12)
    counts = await run(world)
    assert len(world.calls) == 50 and counts["checked"] == 50
    assert counts["stopped"] == "run_limit"


async def test_a_failing_account_list_returns_counts_without_raising(world, caplog):
    world.accounts_broken = True
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert counts["checked"] == 0 and world.calls == []
    assert "paypal_topup_sweep_accounts_failed error=RuntimeError" in caplog.text


def test_every_sweep_statement_is_tenant_scoped_by_the_repository_guard():
    schema = runpy.run_path(str(BACKEND / "scripts" / "rls_acquire_inventory.py"))
    protected, tenant_tables = schema["discover_rls_tables"](BACKEND)
    scanner = runpy.run_path(str(BACKEND / "scripts" / "tenant_sql_inventory.py"))
    path = Path(sweep.__file__)
    findings = scanner["scan_source"](
        path.read_text(encoding="utf-8-sig"),
        relative_path="app/domain/services/paypal_topup_sweep.py",
        protected_tables=protected, tenant_tables=tenant_tables,
    )
    assert [f["tables"] for f in findings] == [["topup_orders"]]
    assert findings[0]["scoped"] is True and not findings[0]["unresolved"]


async def test_the_statement_gets_one_pass_time_for_every_account(world):
    from datetime import datetime, timezone
    as_of = datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc)
    for tenant, n in ((T_A, 1), (T_B, 2), (T_C, 3)):
        world.add(tenant, n, 12)
    await run(world, as_of=as_of)
    due = [a for _t, sql, a in world.statements if sql == sweep.Q_DUE]
    assert len(due) == 3 and all(a[3] == as_of for a in due)
    assert "NOW()" not in sweep.Q_DUE and "$4::timestamptz" in sweep.Q_DUE


async def test_accounts_are_rotated_by_the_five_minute_slot(world):
    from datetime import datetime, timezone
    base = int(datetime(2026, 12, 2, 10, 0, tzinfo=timezone.utc).timestamp())
    slot = base // sweep.BUCKET_SECONDS
    slot += (1 - slot % 3)  # slot number is 1 modulo 3
    as_of = datetime.fromtimestamp(slot * sweep.BUCKET_SECONDS + 7, tz=timezone.utc)
    for tenant, n in ((T_A, 1), (T_B, 2), (T_C, 3)):
        world.add(tenant, n, 12)
    await run(world, as_of=as_of)
    due = [t for t, sql, _a in world.statements if sql == sweep.Q_DUE]
    assert due == [T_B, T_C, T_A]


async def test_a_transient_database_error_writes_no_review(world, caplog):
    import asyncpg
    world.add(T_A, 1, 61, asyncpg.PostgresError("pool down"))
    world.add(T_A, 2, 61, TimeoutError())
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert counts["errors"] == 2 and counts["reviews"] == 0 and world.reviews == []
    assert caplog.text.count("transient=True") == 2


async def test_a_non_transient_error_after_an_hour_still_writes_the_review(world, caplog):
    world.add(T_A, 1, 61, RuntimeError("boom"))
    caplog.set_level(logging.INFO)
    await run(world)
    assert world.reviews == [(_oid(1), "ORDER-1", "sweep_settle_error")]
    assert "transient=False" in caplog.text


async def test_an_empty_account_list_is_logged_and_reported(world, caplog):
    caplog.set_level(logging.INFO)
    counts = await run(world)
    assert counts["stopped"] == "no_accounts"
    assert "paypal_topup_sweep_no_accounts" in caplog.text
