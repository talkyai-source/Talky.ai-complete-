"""Exercise the two launch call paths using local PostgreSQL and a loopback HTTP bridge.

No PBX, carrier, speech provider, customer detail or third-party integration is
involved. Run on an empty throwaway copy. The caller discards the copy after
the test rather than disabling immutable record or policy audit triggers.
"""
from __future__ import annotations

import asyncio
import os
import re
import secrets
import socket
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from aiohttp import web

from app.core.db import _register_jsonb_codecs
from app.core.postgres_adapter import Client
from app.core.security.tenant_scope import bypass_scope
from app.domain.models.dialer_job import CallOutcome, DialerJob
from app.domain.services.call_service import CallService
from app.domain.services.telephony.inbound_router import resolve_inbound_route
from app.domain.services.telephony.outcome_resolver import resolve_call_outcome
from app.workers.dialer_worker import DialerWorker

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def local_calls():
    dsn = os.getenv("TEST_LAUNCH_CALLS_DATABASE_URL")
    if not dsn:
        pytest.skip("Requires its own migrated local launch calls database")
    location = urlsplit(dsn)
    if (location.scheme != "postgresql" or location.hostname != "127.0.0.1"
            or location.query or location.fragment or not re.fullmatch(r"/launch_calls_[0-9a-f]{32}_test", location.path)
            or dsn != os.getenv("DATABASE_URL") or dsn != os.getenv("TEST_DATABASE_URL")):
        raise RuntimeError("Requires an isolated local launch calls database")
    conn = await asyncpg.connect(dsn, timeout=10)
    role = "launch_calls_" + uuid4().hex
    pool = None
    created = False
    try:
        assert await conn.fetchval("SELECT current_database()") == location.path[1:]
        assert not await conn.fetchval("SELECT EXISTS (SELECT FROM tenants)")
        await conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        created = True
        await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await conn.execute(f'GRANT SELECT, INSERT, UPDATE ON ALL TABLES IN SCHEMA public TO "{role}"')
        await conn.execute(f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"')

        async def setup(c):
            await c.execute(f'SET ROLE "{role}"')

        pool = await asyncpg.create_pool(dsn, setup=setup, init=_register_jsonb_codecs, min_size=2, max_size=5)
        tenants = [uuid4(), uuid4()]
        for tenant in tenants:
            await conn.execute(
                """INSERT INTO tenants(id,business_name,plan_id,minutes_allocated,subscription_status,allowance_anchor_at)
                   VALUES($1,'Private call rehearsal','basic',300,'active',now()-interval '1 day')""", tenant)
        async with pool.acquire() as lease:
            assert not await lease.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
        yield SimpleNamespace(owner=conn, pool=pool, tenants=tenants)
    finally:
        try:
            if pool:
                await pool.close()
            if created:
                await conn.execute(f'DROP OWNED BY "{role}"')
                await conn.execute(f'DROP ROLE "{role}"')
        finally:
            await conn.close()


async def _route(db, i):
    conn, tenant = db.owner, db.tenants[i]
    phone, trunk, config, assignment, campaign = (uuid4() for _ in range(5))
    did = "+1202555018" + str(i)
    await conn.execute(
        """INSERT INTO campaigns(id,tenant_id,name,status,system_prompt,voice_id,direction)
           VALUES($1,$2,'Appointment desk','running','Use the correct desk.','local-demo','inbound')""",
        campaign, tenant)
    await conn.execute(
        """INSERT INTO tenant_phone_numbers(id,tenant_id,e164,status,verification_method,verified_at)
           VALUES($1,$2,$3,'verified','manual_admin',NOW())""", phone, tenant, did)
    await conn.execute(
        """INSERT INTO tenant_sip_trunks(id,tenant_id,trunk_name,sip_domain,direction,is_active,
               live_registration_status,live_status_checked_at)
           VALUES($1,$2,'Private route','sip.example.invalid','inbound',TRUE,'loaded',NOW())""", trunk, tenant)
    await conn.execute(
        """INSERT INTO inbound_campaign_configs(id,tenant_id,campaign_id,name,status,config_checksum)
           VALUES($1,$2,$3,'Private rehearsal','active',$4)""", config, tenant, campaign, "a" * 64)
    await conn.execute(
        """INSERT INTO inbound_did_assignments(id,tenant_id,phone_number_id,campaign_id,config_id,
               sip_trunk_id,canonical_did,status,version,valid_from)
           VALUES($1,$2,$3,$4,$5,$6,$7,'active',1,NOW()-INTERVAL '1 minute')""",
        assignment, tenant, phone, campaign, config, trunk, did)
    await conn.execute(
        """INSERT INTO tenant_inbound_controls(tenant_id,inbound_enabled) VALUES($1,true)
           ON CONFLICT(tenant_id) DO UPDATE SET inbound_enabled=true""", tenant)
    return SimpleNamespace(tenant=tenant, campaign=campaign, trunk=trunk, config=config, phone=phone,
                           assignment=assignment, did=did)


async def _inbound(db):
    first, second = await _route(db, 0), await _route(db, 1)

    async def route(target, context=None):
        return await resolve_inbound_route(db.pool, called_did=target, context=context, environment="test")

    async def verified(target, expected):
        result = await route(target, "from-tenant-" + str(expected.tenant))
        assert result.resolved and not result.fallback and not result.rejected, result.reason
        assert result.tenant_id == str(expected.tenant) and result.campaign_id == str(expected.campaign)
        assert result.sip_trunk_id == str(expected.trunk) and result.config_id == str(expected.config)
        assert result.called_did_id == str(expected.phone) and result.inbound_campaign_id == str(expected.assignment)

    await verified("sip:" + first.did + "@local.invalid", first)
    await verified("tel:" + second.did, second)
    for did, context, reason in [
        ("+12025550182", None, "unknown_did"),
        (first.did, "from-tenant-" + str(second.tenant), "tenant_conflict"),
    ]:
        rejected = await route(did, context)
        assert rejected.rejected and not rejected.fallback and rejected.reason == reason
        assert not rejected.tenant_id and not rejected.campaign_id
    cases = [
        ("tenant_inbound_controls", "tenant_id", first.tenant, "inbound_enabled", False),
        ("tenant_sip_trunks", "id", first.trunk, "is_active", False),
        ("tenant_phone_numbers", "id", first.phone, "status", "suspended"),
        ("inbound_did_assignments", "id", first.assignment, "status", "paused"),
        ("inbound_campaign_configs", "id", first.config, "status", "paused"),
        ("campaigns", "id", first.campaign, "status", "paused"),
    ]
    for table, key, identity, field, replacement in cases:
        original = await db.owner.fetchval(f"SELECT {field} FROM {table} WHERE {key}=$1", identity)
        update = f"UPDATE {table} SET {field}=$2 WHERE {key}=$1"
        assert await db.owner.execute(update, identity, replacement) == "UPDATE 1"
        rejected = await route(first.did)
        assert rejected.rejected and not rejected.fallback and rejected.reason == "unknown_did", table
        await verified(second.did, second)
        assert await db.owner.execute(update, identity, original) == "UPDATE 1"
        await verified(first.did, first)
    return first, second


async def _outbound(db, monkeypatch):
    owner, tenant = db.owner, db.tenants[0]
    campaign, lead, job, provider = (uuid4() for _ in range(4))
    destination = "+12025550188"
    source = "+12025550189"
    await owner.execute(
        """INSERT INTO campaigns(id,tenant_id,name,direction,status,total_leads)
           VALUES($1,$2,'Local check','outbound','running',1)""", campaign, tenant)
    await owner.execute(
        """INSERT INTO leads(id,tenant_id,campaign_id,phone_number,status)
           VALUES($1,$2,$3,$4,'pending')""", lead, tenant, campaign, destination)
    await owner.execute(
        """INSERT INTO dialer_jobs(id,tenant_id,campaign_id,lead_id,phone_number,status,attempt_number)
           VALUES($1,$2,$3,$4,$5,'processing',1)""", job, tenant, campaign, lead, destination)
    request_job = DialerJob(job_id=str(job), tenant_id=str(tenant), campaign_id=str(campaign),
                            lead_id=str(lead), phone_number=destination)
    worker = DialerWorker()
    worker._db_pool = db.pool
    intent = await worker._create_call_intent(request_job)
    assert intent.created
    key = secrets.token_urlsafe(32)
    monkeypatch.setenv("INTERNAL_SERVICE_TOKEN", key)
    attempts = []

    async def local_bridge(request):
        assert request.remote == "127.0.0.1"
        assert request.headers.get("X-Internal-Service-Token") == key
        payload = await request.json()
        for name, expected in {
            "tenant_id": str(tenant), "campaign_id": str(campaign), "lead_id": str(lead),
            "caller_id": source, "destination": destination, "dialer_job_id": str(job),
            "durable_call_id": intent.call_id, "talklee_call_id": intent.talklee_call_id, "dialer_attempt_number": 1,
        }.items():
            assert payload[name] == expected
        attempts.append(payload["durable_call_id"])
        if len(attempts) == 1:
            return web.json_response({"detail": "Line still loading"}, status=503)
        return web.json_response({"call_id": str(provider), "adapter": "asterisk"}, status=202)

    app = web.Application()
    app.router.add_post("/api/v1/sip/telephony/call", local_bridge)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
            await web.SockSite(runner, sock).start()
            monkeypatch.setenv("API_BASE_URL", f"http://127.0.0.1:{port}")
            config = SimpleNamespace(caller_id=source)
            assert await worker._make_call(request_job, config, call_intent=intent) == worker._PIPELINE_UNAVAILABLE
            assert await owner.fetchval("SELECT count(*) FROM calls WHERE dialer_job_id=$1", job) == 1
            reference = await worker._make_call(request_job, config, call_intent=intent)
            assert reference == str(provider)
            await worker._bind_call_intent(request_job, intent, reference)
            await worker._bind_call_intent(request_job, intent, reference)
            assert attempts == [intent.call_id, intent.call_id]
    finally:
        await runner.cleanup()
    assert await owner.fetchval("SELECT status FROM calls WHERE id=$1", intent.call_id) == "dialing"
    # The far end spoke once and the network dropped. Report a conversation,
    # not a failed dial which would cause another attempt.
    talk = SimpleNamespace(call_session=SimpleNamespace(conversation_history=[SimpleNamespace(role="user")]))
    outcome = resolve_call_outcome(talk, hangup_reason="38")
    assert outcome == CallOutcome.ANSWERED
    service = CallService(Client(db.pool), db_pool=db.pool)
    monkeypatch.setattr(service, "_schedule_crm_sync", lambda _call: None)

    async def finish():
        with bypass_scope(str(tenant)):
            return await service.handle_call_status(intent.call_id, outcome, 42)

    settled = await asyncio.gather(finish(), finish())
    assert all(result.durable for result in settled), [v.error for v in settled]
    assert sum(result.applied for result in settled) == 1
    result = await owner.fetchrow(
        """SELECT ca.status,ca.outcome,ca.duration_seconds,ca.provider_call_id,ca.terminal_settled_at IS NOT NULL,
                  l.status,l.call_attempts,l.last_call_result,c.calls_completed,COALESCE(c.calls_failed,0),j.status
           FROM calls ca JOIN leads l ON ca.lead_id=l.id AND ca.tenant_id=l.tenant_id
           JOIN campaigns c ON c.id=ca.campaign_id AND ca.tenant_id=c.tenant_id
           JOIN dialer_jobs j ON j.id=ca.dialer_job_id AND ca.tenant_id=j.tenant_id
           WHERE ca.id=$1 AND ca.tenant_id=$2 AND ca.campaign_id=$3 AND ca.lead_id=$4 AND ca.dialer_job_id=$5""",
        intent.call_id, tenant, campaign, lead, job)
    assert tuple(result) == ("completed", "answered", 42, str(provider), True,
                             "contacted", 1, "answered", 1, 0, "completed")
    assert await owner.fetchval("SELECT count(*) FROM calls WHERE tenant_id=$1", db.tenants[1]) == 0


@pytest.mark.asyncio
async def test_two_inbound_numbers_and_one_outbound_call_with_provider_retry(local_calls, monkeypatch):
    await _inbound(local_calls)
    await _outbound(local_calls, monkeypatch)
