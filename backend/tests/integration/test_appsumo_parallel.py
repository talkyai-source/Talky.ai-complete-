"""Synthetic PostgreSQL admission races. No SIP, network provider, or customer data."""
import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from time import perf_counter
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import pytest
from tests.integration.appsumo_store import STORES, meter_store

from app.domain.services.appsumo import PAUSED_PLAN, PLAN_PREFIX
from app.domain.services.appsumo.licenses import apply_change, claim, fingerprint, issue_ticket, publish
from app.domain.services.call_guard import CallGuard
from app.domain.services.minutes_quota import compute_minutes_status
from tests.integration.test_appsumo_pg import _dsn, _event, _tier

pytestmark = pytest.mark.integration


@dataclass(frozen=True)
class _Workspace:
    tid: UUID
    campaign: UUID
    limit: int
    version: str
    subject_digest: bytes


async def _create(db, count):
    tid, owner, ref = uuid4(), uuid4(), fingerprint(uuid4().hex)
    name = "Synthetic " + uuid4().hex
    spec = _tier(version=uuid4().hex, partner_plan_name=name, concurrent_calls=count, minutes=count)
    await publish(db, [spec])
    await db.execute("INSERT INTO tenants(id,business_name) VALUES ($1,'Local test')", tid)
    await db.execute(
        """INSERT INTO user_profiles(id,email,tenant_id,role,is_active,is_verified,email_verified_at)
           VALUES($1,$2,$3,'tenant_admin',true,true,now())""", owner, f"{owner}@example.invalid", tid)
    await db.execute(
        """INSERT INTO tenant_users(user_id,tenant_id,role_id,is_primary,status)
           SELECT $1,$2,id,true,'active' FROM roles WHERE name='tenant_admin'""", owner, tid)
    await apply_change(db, replace(_event("activate"), fingerprint=ref, partner_plan_name=name))
    subject = uuid4().hex
    ticket = await issue_ticket(db, ref, subject, spec.tier, issued_at=100)
    assert await claim(db, ticket, tid, owner) == "bound"
    campaign = await db.fetchval(
        "INSERT INTO campaigns(tenant_id,name,status) VALUES($1,'Synthetic','running') RETURNING id", tid)
    return _Workspace(tid, campaign, count, spec.version, fingerprint(subject))


async def _clean(db, example):
    grant = await db.fetchval(
        "SELECT id FROM appsumo_licenses WHERE tenant_id=$1 AND version=$2", example.tid, example.version)
    for name in ("appsumo_events", "appsumo_license_refs"):
        await db.execute(f"DELETE FROM {name} WHERE license_id=$1", grant)
    await db.execute("DELETE FROM appsumo_licenses WHERE id=$1 AND tenant_id=$2", grant, example.tid)
    await db.execute("DELETE FROM appsumo_signouts WHERE buyer_digest=$1", example.subject_digest)
    for name in ("crm_deliveries", "calls", "campaigns", "tenant_users", "user_profiles"):
        await db.execute(f"DELETE FROM {name} WHERE tenant_id=$1", example.tid)
    await db.execute("DELETE FROM tenants WHERE id=$1", example.tid)
    await db.execute("DELETE FROM plans WHERE id=$1", PLAN_PREFIX + example.version)
    await db.execute("DELETE FROM appsumo_tiers WHERE version=$1", example.version)


@asynccontextmanager
async def _workspaces(count):
    async with asyncpg.create_pool(_dsn(), min_size=2, max_size=count+2, timeout=6, command_timeout=15) as pool:
        async with pool.acquire() as db, db.transaction():
            await db.execute("SET LOCAL app.bypass_rls='on'")
            existed = await db.fetchval("SELECT EXISTS(SELECT 1 FROM plans WHERE id=$1)", PAUSED_PLAN)
            examples = [await _create(db, size) for size in (count // 2, count - count // 2)]
        try:
            yield pool, examples
        finally:
            async with pool.acquire() as db, db.transaction():
                await db.execute("SET LOCAL app.bypass_rls='on'")
                for workspace in examples:
                    await _clean(db, workspace)
                if not existed:
                    await db.execute(
                        "DELETE FROM plans WHERE id=$1 AND NOT EXISTS(SELECT 1 FROM tenants WHERE plan_id=$1)",
                        PAUSED_PLAN)


async def _race(examples, attempt):
    contenders = [(example, n) for example in examples for n in range(example.limit + 1)]
    barrier = asyncio.Barrier(len(contenders))

    async def contender(workspace, n):
        await barrier.wait()
        if await attempt(workspace, n):
            return workspace.tid

    async with asyncio.timeout(25), asyncio.TaskGroup() as group:
        tasks = [group.create_task(contender(example, n)) for example, n in contenders]
    result = Counter(task.result() for task in tasks)
    assert result[None] == 2
    assert all(result[example.tid] == example.limit for example in examples)


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [3, 10])
@pytest.mark.parametrize("mode", STORES)
async def test_two_workspaces_last_slot_and_last_minute_with_direct_and_queued_contenders(count, mode):
    async with _workspaces(count) as (pool, examples), meter_store(mode, *(w.tid for w in examples)) as store:
        guard = SimpleNamespace(_db_pool=pool, _redis=store)

        async def reserve(workspace, n):
            # The same identifiers are deliberately used in both workspaces.
            source = {"lead_id": f"queued-{n}"} if n % 2 else {"call_id": f"direct-{n}"}
            result = await CallGuard._check_minutes_quota(
                guard, str(workspace.tid), estimated_duration_seconds=60, **source)
            if not result.passed:
                assert result.reason.startswith("minutes_quota_exhausted")
            return result.passed

        async def insert(workspace, _):
            try:
                async with pool.acquire() as db, db.transaction():
                    await db.execute("SELECT set_config('app.current_tenant_id',$1,true)", str(workspace.tid))
                    await db.execute("INSERT INTO calls(tenant_id,campaign_id,phone_number) VALUES($1,$2,'000')",
                                     workspace.tid, workspace.campaign)
                return True
            except asyncpg.CheckViolationError as exc:
                assert str(exc).splitlines()[0] == "deal_concurrency"
                return False

        start = perf_counter()
        await _race(examples, reserve)
        after_minutes = perf_counter()
        await _race(examples, insert)
        after_inserts = perf_counter()
        async with pool.acquire() as db, db.transaction():
            await db.execute("SET LOCAL app.bypass_rls='on'")
            for example in examples:
                tid = example.tid
                assert await db.fetchval("SELECT count(*) FROM calls WHERE tenant_id=$1", tid) == example.limit
                assert await store.zcard("minutes:pending:" + str(tid)) == example.limit
                # A cancelled attempt releases its slot. A second terminal callback must not bill twice.
                assert await db.execute(
                    """UPDATE calls SET status='cancelled',duration_seconds=0 WHERE id=(
                         SELECT id FROM calls WHERE tenant_id=$1 ORDER BY id LIMIT 1) AND tenant_id=$1""",
                    tid) == "UPDATE 1"
                await db.execute("INSERT INTO calls(tenant_id,campaign_id,phone_number) VALUES($1,$2,'000')",
                                 tid, example.campaign)
                settle = """UPDATE calls SET status='completed',duration_seconds=60
                            WHERE tenant_id=$1 AND duration_seconds IS NULL"""
                assert await db.execute(settle, tid) == f"UPDATE {example.limit}"
                assert await db.execute(settle, tid) == "UPDATE 0"
                status = await compute_minutes_status(db, str(tid))
                assert status.used_minutes == example.limit and status.exhausted and status.remaining_minutes == 0
        print(f"tenants=2 contenders={count+2} accepted={count} refused=2 "
              f"reservation_ms={(after_minutes-start)*1000:.1f} insert_ms={(after_inserts-after_minutes)*1000:.1f}")
