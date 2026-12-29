"""Monthly allowance boundaries and paid balances on the real meter."""
from contextlib import asynccontextmanager
from types import SimpleNamespace

import asyncpg
import pytest
from tests.integration.appsumo_store import STORES, meter_store

from app.domain.services.appsumo.account import account_view
from app.domain.services.appsumo.licenses import apply_change
from app.domain.services.call_guard import CallGuard
from app.domain.services.minutes_quota import compute_minutes_status, outbound_remaining_seconds
from app.domain.services.topup_usage import record_topup_usage
from tests.integration.test_appsumo_pg import _bind, _event, _refused, workspace_fixture as workspace_fixture

pytestmark = pytest.mark.integration


async def _balance(example):
    return (await account_view(example.conn, example.a))["usage"]


async def _start(example, *, months=0, bought=0):
    await _bind(example)
    db = example.conn
    at = await db.fetchval(
        """UPDATE tenants
              SET allowance_anchor_at=now()-interval '2 days'-make_interval(months=>$2)
            WHERE id=$1 RETURNING allowance_anchor_at""", example.a, months)
    if bought:
        await db.execute(
            """INSERT INTO billing_ledger(tenant_id,kind,minutes_delta,created_at)
               VALUES($1,'topup',$2,$3)""", example.a, bought, at)
    return await db.fetchval(
        "INSERT INTO campaigns(tenant_id,name,status) VALUES($1,'Example','running') RETURNING id", example.a)


async def _call(example, campaign, seconds, month=0, *, demo=False, status='completed'):
    return await example.conn.fetchval(
        """INSERT INTO calls(tenant_id,campaign_id,phone_number,duration_seconds,status,is_test,created_at)
             SELECT id,$2,'000',$3,$4,$5,allowance_anchor_at+make_interval(months=>$6)+interval '35 minutes'
             FROM tenants WHERE id=$1 RETURNING id""", example.a, campaign, seconds, status, demo, month)


@pytest.mark.asyncio
async def test_closed_allowances_are_charged_once_and_only_paid_minutes_carry_forward(deal):
    db, tid = deal.conn, str(deal.a)
    campaign = await _start(deal, months=2, bought=12)
    await _call(deal, campaign, 601)
    await _call(deal, campaign, 119)
    await _call(deal, campaign, 780, 1)
    await _call(deal, campaign, 800, 1, demo=True)
    await _call(deal, campaign, 0, 1, status="failed")
    first = await account_view(db, deal.a)
    assert first["window_start"] < await db.fetchval("SELECT NOW()") < first["renews_at"]
    assert first["usage"] == dict(included_minutes_left=10, purchased_minutes_left=7,
                                  used_minutes=0, remaining_minutes=17)
    assert await record_topup_usage(db, tid) == 5
    assert await record_topup_usage(db, tid) == 0
    assert await _balance(deal) == first["usage"]
    assert await db.fetchval(
        "SELECT count(*) FROM billing_ledger WHERE tenant_id=$1 AND kind='adjustment'", deal.a) == 2
    await _call(deal, campaign, 59, 2)
    assert await outbound_remaining_seconds(db, tid) == 17 * 60 - 59
    await _call(deal, campaign, 1, 2)
    assert await outbound_remaining_seconds(db, tid) == 16 * 60
    assert await _balance(deal) == dict(included_minutes_left=9, purchased_minutes_left=7,
                                        used_minutes=1, remaining_minutes=16)


@pytest.mark.asyncio
async def test_paid_usage_before_upgrade_and_revocation_is_never_granted_twice(deal):
    db = deal.conn
    campaign = await _start(deal, bought=7)
    await _call(deal, campaign, 12 * 60)
    before = await account_view(db, deal.a)
    assert before["usage"]["purchased_minutes_left"] == 5
    step = _event("upgrade", 3, 2, old="one", ref="two")
    assert await apply_change(db, step) == "applied"
    assert await apply_change(db, step) == "duplicate"
    after = await account_view(db, deal.a)
    assert before["renews_at"] == after["renews_at"]
    assert after["usage"] == dict(included_minutes_left=8, purchased_minutes_left=5,
                                  used_minutes=12, remaining_minutes=13)
    await apply_change(db, _event("deactivate", 4, 2, ref="two"))
    assert await _balance(deal) == dict(included_minutes_left=0, purchased_minutes_left=5,
                                        used_minutes=0, remaining_minutes=5)


@pytest.mark.asyncio
async def test_repeated_downgrade_can_never_restore_spent_paid_minutes(deal):
    db = deal.conn
    campaign = await _start(deal, bought=7)
    await apply_change(db, _event("upgrade", 3, 2, old="one", ref="two"))
    await _call(deal, campaign, 22 * 60)
    down = _event("downgrade", 4, 1, old="two", ref="three")
    assert (await _balance(deal))["purchased_minutes_left"] == 5
    assert await apply_change(db, down) == "applied"
    assert await apply_change(db, down) == "duplicate"
    assert (await _balance(deal))["purchased_minutes_left"] == 5
    await _call(deal, campaign, 60)
    assert (await _balance(deal))["purchased_minutes_left"] == 4
    await apply_change(db, _event("upgrade", 5, 2, old="three", ref="four"))
    assert (await _balance(deal))["purchased_minutes_left"] == 4


@pytest.mark.asyncio
async def test_excess_deployed_agents_after_downgrade_must_be_resolved_before_more_calls(deal):
    db = deal.conn
    campaign = await _start(deal)
    await apply_change(db, _event("upgrade", 3, 2, old="one", ref="two"))
    extra = await db.fetchval(
        "INSERT INTO campaigns(tenant_id,name,status) VALUES($1,'Second','scheduled') RETURNING id", deal.a)
    await apply_change(db, _event("downgrade", 4, 1, old="two", ref="three"))
    assert await db.fetchval("SELECT count(*) FROM campaigns WHERE tenant_id=$1", deal.a) == 2
    insert = "INSERT INTO calls(tenant_id,campaign_id,phone_number) VALUES($1,$2,'000')"
    await _refused(db, "deal_agents", insert, deal.a, campaign)
    await db.execute("UPDATE campaigns SET status='paused' WHERE id=$1 AND tenant_id=$2", extra, deal.a)
    assert await db.execute(insert, deal.a, campaign) == "INSERT 0 1"


class _BrokenStore:
    async def eval(self, *args):
        raise ConnectionError("simulated outage")


def _guard(example, store, monkeypatch):
    @asynccontextmanager
    async def acquire(pool, tenant):
        assert pool is example and tenant == str(example.a)
        yield example.conn

    monkeypatch.setattr("app.domain.services.call_guard.acquire_with_tenant", acquire)
    return SimpleNamespace(_db_pool=example, _redis=store)


@pytest.mark.parametrize("store", [None, _BrokenStore()])
@pytest.mark.asyncio
async def test_atomic_reservation_is_required_for_a_deal_even_during_outage(deal, monkeypatch, store):
    await _start(deal)
    guard = _guard(deal, store, monkeypatch)
    result = await CallGuard._check_minutes_quota(guard, str(deal.a), lead_id="candidate")
    assert not result.passed and result.reason == "metering_unavailable"


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", STORES)
async def test_direct_and_queued_checks_share_one_deal_minute_and_exhaustion(deal, monkeypatch, mode):
    db, tid = deal.conn, str(deal.a)
    campaign = await _start(deal)
    await _call(deal, campaign, 540)
    async with meter_store(mode, deal.a) as store:
        guard = _guard(deal, store, monkeypatch)
        check = CallGuard._check_minutes_quota
        assert (await check(guard, tid, lead_id="queued")).passed
        assert not (await check(guard, tid, call_id="direct")).passed
        assert (await check(guard, tid, lead_id="queued", call_id="bridge")).passed
        await _call(deal, campaign, 60)
        assert not (await check(guard, tid, lead_id="queued")).passed
        assert not (await check(guard, tid, call_id="new")).passed
    assert (await compute_minutes_status(db, tid)).exhausted
    assert await outbound_remaining_seconds(db, tid) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", STORES)
async def test_corrupted_allocation_cannot_turn_a_capped_license_into_extra_minutes(deal, monkeypatch, mode):
    await _start(deal)
    db = deal.conn
    async with meter_store(mode, deal.a) as store:
        guard = _guard(deal, store, monkeypatch)
        with pytest.raises(asyncpg.CheckViolationError, match="deal_unavailable"):
            async with db.transaction():
                await db.execute("UPDATE tenants SET minutes_allocated=minutes_allocated+1 WHERE id=$1", deal.a)
                result = await CallGuard._check_minutes_quota(guard, str(deal.a), lead_id="example")
                assert not result.passed and result.details["minutes_state"] == "unavailable"
                await db.execute("SET CONSTRAINTS appsumo_projected_minutes IMMEDIATE")
    assert (await compute_minutes_status(db, str(deal.a))).allocated == 10


@pytest.mark.asyncio
@pytest.mark.parametrize("first,second", [(9, 1), (1, 9), (3, 7)])
@pytest.mark.parametrize("mode", STORES)
async def test_short_and_long_reservations_keep_their_own_minutes(deal, monkeypatch, first, second, mode):
    await _start(deal)
    tid = str(deal.a)
    async with meter_store(mode, deal.a) as store:
        guard = _guard(deal, store, monkeypatch)
        check = CallGuard._check_minutes_quota
        assert (await check(guard, tid, lead_id="queued", estimated_duration_seconds=first * 60)).passed
        assert (await check(guard, tid, call_id="direct", estimated_duration_seconds=second * 60)).passed
        assert (await check(guard, tid, lead_id="queued", call_id="bridge", estimated_duration_seconds=60)).passed
        extra = await check(guard, tid, call_id="cannot-fit", estimated_duration_seconds=60)
        assert not extra.passed and extra.reason.startswith("minutes_quota_exhausted")
        assert await store.zcard("minutes:pending:" + tid) == 2
        # The original hold survives a larger rejected request and a shorter recheck.
        assert not (await check(guard, tid, lead_id="queued", estimated_duration_seconds=first * 60 + 1)).passed
        assert not (await check(guard, tid, job_id="retry", estimated_duration_seconds=60)).passed
        await store.zadd("minutes:pending:" + tid, {"queued": 1})
        assert (await check(guard, tid, call_id="replacement", estimated_duration_seconds=first * 60)).passed
        assert not (await check(guard, tid, call_id="another", estimated_duration_seconds=1)).passed


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", STORES)
async def test_unpriced_pending_deal_attempt_keeps_other_calls_out_until_expiry(deal, monkeypatch, mode):
    import time

    await _start(deal)
    tid = str(deal.a)
    async with meter_store(mode, deal.a) as store:
        guard = _guard(deal, store, monkeypatch)
        await store.zadd("minutes:pending:" + tid, {"legacy": time.time() + 10})
        check = CallGuard._check_minutes_quota
        refused = await check(guard, tid, call_id="new")
        assert not refused.passed and refused.reason == "metering_unavailable"
        assert await store.zcard("minutes:pending:" + tid) == 1
        await store.zadd("minutes:pending:" + tid, {"legacy": 1})
        assert (await check(guard, tid, call_id="new")).passed


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", STORES)
@pytest.mark.parametrize("missing", ["cost", "member"])
async def test_partial_reservation_loss_never_admits_extra_calls(deal, monkeypatch, missing, mode):
    await _start(deal)
    tid = str(deal.a)
    pending = "minutes:pending:" + tid
    costs = "minutes:weights:{" + pending + "}"
    async with meter_store(mode, deal.a) as store:
        guard = _guard(deal, store, monkeypatch)
        check = CallGuard._check_minutes_quota
        assert (await check(guard, tid, call_id="first", estimated_duration_seconds=600)).passed
        assert 0 < await store.ttl(pending) <= 35
        assert 0 < await store.ttl(costs) <= 35
        await store.delete(costs if missing == "cost" else pending)
        result = await check(guard, tid, call_id="second", estimated_duration_seconds=60)
        assert not result.passed and result.reason == "metering_unavailable"
        assert await store.zscore(pending, "second") is None


@pytest.mark.asyncio
async def test_deal_rejects_invalid_estimates_before_contacting_the_store(deal, monkeypatch):
    await _start(deal)
    tid = str(deal.a)
    async with meter_store("memory", deal.a) as store:
        guard = _guard(deal, store, monkeypatch)
        for value in (True, 0, -1, 0.5, "60"):
            denied = await CallGuard._check_minutes_quota(guard, tid, call_id="invalid",
                                                          estimated_duration_seconds=value)
            assert not denied.passed and denied.reason == "metering_unavailable"
        assert not await store.exists("minutes:pending:" + tid)
