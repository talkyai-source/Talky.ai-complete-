"""Exercise two competing requests with distinct PostgreSQL connections."""
import asyncio
from dataclasses import replace
from uuid import uuid4

import asyncpg
import pytest

from app.domain.services.appsumo.licenses import (
    PAUSED_PLAN, DealError, apply_change, claim, fingerprint, issue_ticket, publish,
)
from tests.integration.test_appsumo_pg import _dsn, _event, _tier

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_concurrent_events_claims_and_last_call_slot_are_single_winner():
    dsn = _dsn()
    connections = [await asyncpg.connect(dsn, timeout=5, command_timeout=15) for _ in range(2)]
    setup, _ = connections
    tid, owner = uuid4(), uuid4()
    name = 'Example ' + uuid4().hex
    spec = _tier(version=uuid4().hex, partner_plan_name=name)
    ref = fingerprint(uuid4().hex)
    existed = await setup.fetchval("SELECT EXISTS(SELECT 1 FROM plans WHERE id=$1)", PAUSED_PLAN)
    license_id = None
    buyer, notice = uuid4().hex, fingerprint(uuid4().hex)

    async def race(action):
        barrier = asyncio.Barrier(2)

        async def contender(conn):
            try:
                async with conn.transaction():
                    await conn.execute("SET LOCAL app.bypass_rls='on'")
                    await barrier.wait()
                    return await action(conn)
            except (DealError, asyncpg.CheckViolationError) as exc:
                return str(exc).splitlines()[0]

        return await asyncio.wait_for(asyncio.gather(*(contender(c) for c in connections)), timeout=20)

    try:
        async with setup.transaction():
            await setup.execute("SET LOCAL app.bypass_rls='on'")
            await publish(setup, [spec])
            await setup.execute("INSERT INTO tenants(id,business_name) VALUES ($1,'Synthetic')", tid)
            await setup.execute(
                """INSERT INTO user_profiles(id,email,tenant_id,role,is_active,is_verified,email_verified_at)
                   VALUES($1,$2,$3,'tenant_admin',true,true,now())""", owner, f"{owner}@example.invalid", tid)
            await setup.execute(
                """INSERT INTO tenant_users(user_id,tenant_id,role_id,is_primary,status)
                   SELECT $1,$2,id,true,'active' FROM roles WHERE name='tenant_admin'""", owner, tid)
        event = replace(_event(), fingerprint=ref, partner_plan_name=name)
        assert sorted(await race(lambda c: apply_change(c, event))) == ["applied", "duplicate"]
        async with setup.transaction():
            await setup.execute("SET LOCAL app.bypass_rls='on'")
            license_id = await setup.fetchval("SELECT license_id FROM appsumo_license_refs WHERE fingerprint=$1", ref)
            await apply_change(setup, replace(event, kind='activate', event_ms=event.event_ms + 1))
            old = await issue_ticket(setup, ref, buyer, spec.tier, issued_at=100)
        record = "SELECT public.appsumo_record_signout($1,$2,$3)"
        assert sorted(await race(lambda c: c.fetchval(record, fingerprint(buyer), notice, 100))) == [False, True]
        assert await race(lambda c: claim(c, old, tid, owner)) == ["invalid_ticket", "invalid_ticket"]
        async with setup.transaction():
            await setup.execute("SET LOCAL app.bypass_rls='on'")
            assert not await setup.fetchval("SELECT tenant_id FROM appsumo_licenses WHERE id=$1", license_id)
            ticket = await issue_ticket(setup, ref, buyer, spec.tier, issued_at=101)
        assert sorted(await race(lambda c: claim(c, ticket, tid, owner))) == ["bound", "invalid_ticket"]
        async with setup.transaction():
            await setup.execute("SET LOCAL app.bypass_rls='on'")
            campaign = await setup.fetchval(
                "INSERT INTO campaigns(tenant_id,name,status) VALUES($1,'Sample','running') RETURNING id", tid)
            assert await setup.fetchval("SELECT minutes_allocated FROM tenants WHERE id=$1", tid) == spec.minutes
        results = await race(lambda c: c.execute(
            "INSERT INTO calls(tenant_id,campaign_id,phone_number) VALUES($1,$2,'000')", tid, campaign))
        assert sorted(results) == ['INSERT 0 1', 'deal_concurrency']
    finally:
        try:
            async with setup.transaction():
                await setup.execute("SET LOCAL app.bypass_rls='on'")
                if not license_id:
                    license_id = await setup.fetchval("SELECT license_id FROM appsumo_license_refs WHERE fingerprint=$1", ref)
                await setup.execute("DELETE FROM appsumo_claims WHERE fingerprint=$1", ref)
                await setup.execute("DELETE FROM appsumo_logout_receipts WHERE receipt=$1", notice)
                await setup.execute("DELETE FROM appsumo_signouts WHERE buyer_digest=$1", fingerprint(buyer))
                if license_id:
                    for table in ('appsumo_events', 'appsumo_license_refs'):
                        await setup.execute(f"DELETE FROM {table} WHERE license_id=$1", license_id)
                    await setup.execute("DELETE FROM appsumo_licenses WHERE id=$1", license_id)
                for table in ('crm_deliveries', 'calls', 'campaigns', 'tenant_users', 'user_profiles'):
                    await setup.execute(f"DELETE FROM {table} WHERE tenant_id=$1", tid)
                await setup.execute("DELETE FROM tenants WHERE id=$1", tid)
                await setup.execute("DELETE FROM plans WHERE id=$1", 'appsumo-' + spec.version)
                if not existed:
                    await setup.execute("DELETE FROM plans WHERE id=$1 AND NOT EXISTS("
                                        "SELECT 1 FROM tenants WHERE plan_id=$1)", PAUSED_PLAN)
                await setup.execute("DELETE FROM appsumo_tiers WHERE version=$1", spec.version)
        finally:
            await asyncio.gather(*(c.close() for c in connections))

@pytest.mark.asyncio
async def test_simultaneous_first_policy_saves_leave_only_the_last_restriction_active():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.api.v1.endpoints.call_limits import TenantCallLimitsSchema, update_tenant_call_limits

    dsn = _dsn()
    tenant = uuid4()
    paused, release = asyncio.Event(), asyncio.Event()
    writers = []

    async def capture(conn):
        writers.append(conn.get_server_pid())

    async def before_commit(**_):
        paused.set()
        await release.wait()

    async with asyncpg.create_pool(dsn, setup=capture, min_size=2, max_size=2, command_timeout=12) as pool:
        async def save(prefix, audit):
            return await update_tenant_call_limits(
                tenant, TenantCallLimitsSchema(blocked_prefixes=[prefix]),
                admin_user=SimpleNamespace(id=str(uuid4())), db_client=SimpleNamespace(pool=pool),
                audit_logger=SimpleNamespace(log=audit),
            )

        observer = await asyncpg.connect(dsn, timeout=5, command_timeout=12)
        try:
            await observer.execute("INSERT INTO tenants(id,business_name) VALUES ($1,'Synthetic')", tenant)
            async with asyncio.timeout(10), asyncio.TaskGroup() as tasks:
                tasks.create_task(save("+1202", AsyncMock(side_effect=before_commit)))
                await paused.wait()
                second = tasks.create_task(save("+1416", AsyncMock()))
                # Wait until the second writer is either blocked by the first or
                # has already committed. No timing assumptions about a lock.
                while not second.done():
                    if len(writers) == 2 and await observer.fetchval(
                        "SELECT $1::int=ANY(pg_blocking_pids($2))", *writers,
                    ):
                        break
                    await asyncio.sleep(0.01)
                release.set()
            records = await observer.fetch(
                "SELECT blocked_prefixes FROM tenant_call_limits WHERE tenant_id=$1 AND is_active", tenant,
            )
            assert [r["blocked_prefixes"] for r in records] == [["+1416"]]
        finally:
            try:
                await observer.execute("DELETE FROM tenant_call_limits WHERE tenant_id=$1", tenant)
                await observer.execute("DELETE FROM tenants WHERE id=$1", tenant)
            finally:
                await observer.close()
