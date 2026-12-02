"""Second lock on the call path, proved against a real PostgreSQL.

The connections here belong to the disposable database's owner, which bypasses
row security exactly like the production application role did: for these
statements the explicit ``tenant_id = $n`` predicate is the only lock. Two
accounts, A and B, each own a campaign, a lead, a call, a voice note, a
credential and a connector. For every changed statement the real function is
run with a real connection and BOTH directions are asserted:

* with the right account it matches its row (and returns what it always did);
* with the other account's id it matches nothing and changes nothing (the row is
  read back through a separate connection).
"""
import json
import os
from types import SimpleNamespace
from urllib.parse import urlparse
from uuid import UUID, uuid4

import asyncpg
import pytest
import pytest_asyncio

from app.domain.services.call_feedback_service import CallFeedbackRepository, StoredFeedbackAudio
from app.domain.services.call_status import CallState, record_call_state
from app.domain.services.credential_resolver import CredentialResolver
from app.domain.services.recording_service import RecordingService
from app.services.connector_lifecycle import (
    ConnectorActor,
    ConnectorLifecycle,
    ConnectorLifecycleError,
)
from app.workers.dialer_worker import DialerWorker

pytestmark = pytest.mark.integration

CALLING_CONFIG = {"batch_size": 7, "timezone": "Asia/Tokyo"}
LEAD_ZONE = "Europe/London"


class _Audit:
    """The audit chain is not under test: a no-op stands in for it."""

    async def lock_transaction(self, conn):
        return None

    async def log_in_transaction(self, conn, **kwargs):
        return uuid4()


class _Decrypt:
    def decrypt(self, value):
        return "sk-synthetic"


@pytest_asyncio.fixture
async def world():
    dsn = os.getenv("TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Explicit disposable TEST_DATABASE_URL required")
    parsed = urlparse(dsn)
    if parsed.hostname not in {"localhost", "127.0.0.1"} or not parsed.path.endswith("_test"):
        pytest.fail("accepts only a disposable localhost *_test database")
    admin = await asyncpg.connect(dsn, timeout=5, command_timeout=10)
    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, timeout=5, command_timeout=10)
    tenants: list[UUID] = []

    async def make_tenant(tag: str) -> SimpleNamespace:
        t = uuid4()
        tenants.append(t)
        await admin.execute("INSERT INTO tenants(id,business_name) VALUES($1,$2)", t, f"Second lock {tag}")
        campaign, lead, call, note, cred, connector, user = (uuid4() for _ in range(7))
        await admin.execute(
            "INSERT INTO user_profiles(id,email,tenant_id) VALUES($1,$2,$3)", user, f"second-lock-{user}@example.test", t)
        phone = f"+1555000{abs(hash(tag)) % 9000 + 1000}"
        await admin.execute(
            "INSERT INTO campaigns(id,tenant_id,name,status,direction,calling_config) "
            "VALUES($1,$2,'Synthetic','running','outbound',$3::jsonb)",
            campaign, t, json.dumps(CALLING_CONFIG))
        await admin.execute(
            "INSERT INTO leads(id,tenant_id,campaign_id,phone_number,status,timezone,last_called_at) "
            "VALUES($1,$2,$3,$4,'pending',$5,'2026-11-01T10:00:00Z')",
            lead, t, campaign, phone, LEAD_ZONE)
        await admin.execute(
            "INSERT INTO calls(id,tenant_id,campaign_id,lead_id,phone_number,status,external_call_uuid) "
            "VALUES($1,$2,$3,$4,$5,'in_call',$6)",
            call, t, campaign, lead, phone, f"talky-out-{tag}-{uuid4().hex}")
        await admin.execute(
            "INSERT INTO call_feedback(id,tenant_id,call_id,audio_storage_provider,audio_bucket,audio_key,"
            "audio_mime_type,audio_size_bytes,audio_sha256) VALUES($1,$2,$3,'local','b',$4,'audio/webm',10,$5)",
            note, t, call, f"k-{uuid4().hex}", "0" * 64)
        await admin.execute(
            "INSERT INTO tenant_ai_credentials(id,tenant_id,provider,credential_kind,encrypted_key,status) "
            "VALUES($1,$2,'openai','api_key','enc','active')", cred, t)
        await admin.execute(
            "INSERT INTO connectors(id,tenant_id,type,provider,name,status,config) "
            "VALUES($1,$2,'email','google','Synthetic','pending','{}')", connector, t)
        ext = await admin.fetchval("SELECT external_call_uuid FROM calls WHERE id=$1", call)
        return SimpleNamespace(
            tenant=str(t), campaign=str(campaign), lead=str(lead), call=str(call), note=str(note),
            cred=str(cred), connector=str(connector), user=str(user), phone=phone, ext=ext)

    try:
        a, b = await make_tenant("A"), await make_tenant("B")
        yield SimpleNamespace(admin=admin, pool=pool, a=a, b=b)
    finally:
        await pool.close()
        for t in tenants:
            await admin.execute("DELETE FROM call_feedback WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM call_events WHERE call_id IN (SELECT id FROM calls WHERE tenant_id=$1)", t)
            await admin.execute("DELETE FROM call_legs WHERE call_id IN (SELECT id FROM calls WHERE tenant_id=$1)", t)
            await admin.execute("DELETE FROM crm_deliveries WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM calls WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM leads WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM campaigns WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM tenant_ai_credentials WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM connector_accounts WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM connectors WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM user_profiles WHERE tenant_id=$1", t)
            await admin.execute("DELETE FROM tenants WHERE id=$1", t)
        await admin.close()


def worker_on(pool) -> DialerWorker:
    worker = DialerWorker()
    worker._db_pool = pool
    return worker


# ------------------------------------------------------------ dialler ------
async def test_dialler_lookups_read_only_the_jobs_own_account(world):
    w = worker_on(world.pool)
    a, b = world.a, world.b
    # B's campaign and lead, asked for under A's job: nothing
    assert await w._get_campaign_calling_config(b.campaign, a.tenant) is None
    assert await w._campaign_inflight_calls(b.campaign, a.tenant) == 0
    assert await w._get_lead_last_called(b.lead, a.tenant) is None
    assert await w._get_lead_timezone(b.lead, a.tenant) is None
    assert await w._get_lead_attempts_today(b.lead, a.tenant) == 0
    # the same ids under B's own job: what they always returned
    assert await w._get_campaign_calling_config(b.campaign, b.tenant) == CALLING_CONFIG
    assert await w._campaign_inflight_calls(b.campaign, b.tenant) == 1
    assert (await w._get_lead_last_called(b.lead, b.tenant)).year == 2026
    assert await w._get_lead_timezone(b.lead, b.tenant) == LEAD_ZONE
    assert await w._get_lead_attempts_today(b.lead, b.tenant) == 1
    # and A's own, symmetric
    assert await w._get_campaign_calling_config(a.campaign, a.tenant) == CALLING_CONFIG
    assert await w._get_lead_attempts_today(a.lead, a.tenant) == 1
    assert await w._get_campaign_calling_config(a.campaign, b.tenant) is None


# ------------------------------------------------------- record_call_state --
async def test_record_call_state_moves_only_the_callers_own_call(world, monkeypatch):
    emitted = []

    async def emit(*args, **kwargs):
        emitted.append(kwargs)

    monkeypatch.setattr("app.domain.services.event_emitter.emit_event_via_pool", emit)
    a, b = world.a, world.b
    # A names B's call id: nothing changes, no event
    await record_call_state(world.pool, call_id=b.call, tenant_id=a.tenant, new_state=CallState.ENDED)
    assert await world.admin.fetchval("SELECT status FROM calls WHERE id=$1::uuid", b.call) == "in_call"
    assert emitted == []
    # the right account moves its call
    await record_call_state(world.pool, call_id=b.call, tenant_id=b.tenant, new_state=CallState.ENDED)
    assert await world.admin.fetchval("SELECT status FROM calls WHERE id=$1::uuid", b.call) == "ended"
    assert len(emitted) == 1
    assert await world.admin.fetchval("SELECT status FROM calls WHERE id=$1::uuid", a.call) == "in_call"


# ----------------------------------------------------------- recordings ----
async def test_recording_url_and_channel_lookup_are_account_scoped(world):
    svc = RecordingService(world.pool, s3_client=object())
    a, b = world.a, world.b
    rec = uuid4()
    await svc._update_call_recording_url(b.call, a.tenant, rec)  # A names B's call
    assert await world.admin.fetchval("SELECT recording_url FROM calls WHERE id=$1::uuid", b.call) is None
    await svc._update_call_recording_url(b.call, b.tenant, rec)
    assert await world.admin.fetchval("SELECT recording_url FROM calls WHERE id=$1::uuid", b.call) == (
        f"/api/v1/recordings/{rec}/stream"
    )

    async with world.pool.acquire() as conn:
        assert await svc._resolve_call_uuid(b.ext, b.tenant, conn) == UUID(b.call)
        assert await svc._resolve_call_uuid(b.ext, a.tenant, conn) is None

    class Spy:
        queries = 0

        async def fetchrow(self, *a, **k):
            Spy.queries += 1

    for bad in (None, "", "not-a-uuid"):
        assert await svc._resolve_call_uuid(b.ext, bad, Spy()) is None
    assert Spy.queries == 0, "a tenant that is not a UUID must run no query"


# ------------------------------------------------------------- voice notes --
def _replacement(tenant, call, previous, user):
    return dict(
        previous_id=previous, feedback_id=str(uuid4()), tenant_id=tenant, call_id=call,
        created_by=user,
        stored=StoredFeedbackAudio(provider="local", bucket="b2", key=f"k2-{uuid4().hex}"),
        mime_type="audio/webm", audio_size_bytes=10, audio_sha256="1" * 64, duration_seconds=1.0,
    )


async def test_voice_note_replace_and_claim_are_account_scoped(world):
    repo = CallFeedbackRepository(world.pool)
    a, b = world.a, world.b
    # A tries to replace and claim B's note
    assert await repo.replace(**_replacement(a.tenant, b.call, b.note, a.user)) is None
    assert await repo.begin_initial_attempt(a.tenant, b.note) is None
    row = await world.admin.fetchrow(
        "SELECT id::text AS id, transcription_attempts FROM call_feedback WHERE call_id=$1::uuid", b.call)
    assert row["id"] == b.note and row["transcription_attempts"] == 0
    # the right account claims and replaces its own
    claimed = await repo.begin_initial_attempt(b.tenant, b.note)
    assert claimed is not None and claimed["transcription_attempts"] == 1
    new_row, superseded = await repo.replace(**_replacement(b.tenant, b.call, b.note, b.user))
    assert str(new_row["id"]) != b.note and superseded.provider == "local"
    assert await world.admin.fetchval("SELECT count(*) FROM call_feedback WHERE call_id=$1::uuid", b.call) == 1


# ---------------------------------------------------------- credentials ----
async def test_credential_touch_stamps_only_the_resolving_accounts_row(world):
    resolver = CredentialResolver(db_pool=world.pool, encryption_service=_Decrypt())
    a, b = world.a, world.b
    outcome, material = await resolver._resolve_tenant(
        provider="openai", tenant_id=a.tenant, credential_kind="api_key")
    assert outcome == "found" or material is not None
    stamped = {
        r["tenant_id"].hex: r["last_used_at"]
        for r in await world.admin.fetch(
            "SELECT tenant_id, last_used_at FROM tenant_ai_credentials WHERE id = ANY($1::uuid[])",
            [UUID(a.cred), UUID(b.cred)])
    }
    assert stamped[UUID(a.tenant).hex] is not None
    assert stamped[UUID(b.tenant).hex] is None


# ----------------------------------------------------------- connectors ----
def lifecycle(world) -> ConnectorLifecycle:
    return ConnectorLifecycle(
        SimpleNamespace(pool=world.pool), actor=ConnectorActor(source="test"), audit_logger=_Audit())


async def test_connector_reject_pending_and_update_config_are_account_scoped(world):
    life = lifecycle(world)
    a, b = world.a, world.b

    async def row():
        return await world.admin.fetchrow(
            "SELECT status, config::text AS config FROM connectors WHERE id=$1::uuid", b.connector)

    # A names B's connector: refused, B's row unchanged
    with pytest.raises(ConnectorLifecycleError):
        await life.reject_pending(a.tenant, b.connector)
    assert (await row())["status"] == "pending"
    await world.admin.execute("UPDATE connectors SET status='active' WHERE id=$1::uuid", b.connector)
    with pytest.raises(ConnectorLifecycleError):
        await life.update_config(a.tenant, b.connector, {"k": "v"}, provider="google")
    assert json.loads((await row())["config"]) == {}
    # the right account saves its own settings
    assert await life.update_config(b.tenant, b.connector, {"k": "v"}, provider="google") == {"k": "v"}
    assert json.loads((await row())["config"]) == {"k": "v"}
    await world.admin.execute("UPDATE connectors SET status='pending' WHERE id=$1::uuid", b.connector)
    await life.reject_pending(b.tenant, b.connector)
    assert (await row())["status"] == "error"


# ------------------------------------------------------- call reviews ------
async def test_call_review_statements_match_only_their_own_account(world, monkeypatch):
    from app.domain.services import conversation_review_service as reviews

    monkeypatch.setattr(reviews, "rewards_enabled", lambda: True)
    monkeypatch.setattr(reviews, "reward_daily_cap", lambda: 1)
    svc = reviews.ConversationReviewService(world.pool)
    a, b = world.a, world.b
    said = dict(tags=["good_conversation"], comment="clear and polite")

    # the right account: saved and paid once; a second save updates the same row
    first = await svc.submit(tenant_id=a.tenant, call_id=a.call, user_id=a.user, rating=5, **said)
    again = await svc.submit(tenant_id=a.tenant, call_id=a.call, user_id=a.user, rating=4, **said)
    assert first["awarded_points"] > 0 and again["awarded_points"] == 0
    assert (again["id"], again["rating"]) == (first["id"], 4)
    mine = await svc.get_my_review(tenant_id=a.tenant, call_id=a.call, user_id=a.user)
    assert mine["id"] == first["id"]
    assert [r["id"] for r in await svc.list_for_call(tenant_id=a.tenant, call_id=a.call)] == [first["id"]]
    assert (await svc.reward_balance(tenant_id=a.tenant, user_id=a.user))["entries"] == 1

    # the same user's points and daily count in ANOTHER account: none there, and
    # the daily cap reached in A (1) does not stop the first award in B
    assert (await svc.reward_balance(tenant_id=b.tenant, user_id=a.user))["entries"] == 0
    in_b = await svc.submit(tenant_id=b.tenant, call_id=b.call, user_id=a.user, rating=5, **said)
    assert in_b["awarded_points"] > 0
    assert (await svc.reward_balance(tenant_id=b.tenant, user_id=a.user))["entries"] == 1
    assert (await svc.reward_balance(tenant_id=a.tenant, user_id=a.user))["entries"] == 1

    # inside one account the daily cap still holds: a second call reviewed by the
    # same user in A on the same day is saved and not paid
    second_call = uuid4()
    await world.admin.execute(
        "INSERT INTO calls(id,tenant_id,campaign_id,lead_id,phone_number,status,external_call_uuid) "
        "VALUES($1,$2,$3,$4,$5,'completed',$6)",
        second_call, UUID(a.tenant), UUID(a.campaign), UUID(a.lead), a.phone, f"talky-out-second-{uuid4().hex}")
    capped = await svc.submit(tenant_id=a.tenant, call_id=str(second_call), user_id=a.user, rating=5, **said)
    assert capped["awarded_points"] == 0 and capped["rating"] == 5
    assert (await svc.reward_balance(tenant_id=a.tenant, user_id=a.user))["entries"] == 1

    # with the call check taken away, the statements themselves refuse the other account
    async def any_call(tenant_id, call_id):
        return {"campaign_id": None, "prompt_template": None, "prompt_version": None, "prompt_hash": None}

    monkeypatch.setattr(svc, "_require_call", any_call)
    assert await svc.get_my_review(tenant_id=b.tenant, call_id=a.call, user_id=a.user) is None
    assert await svc.list_for_call(tenant_id=b.tenant, call_id=a.call) == []
    with pytest.raises(reviews.ReviewCallNotFoundError):
        await svc.submit(tenant_id=b.tenant, call_id=a.call, user_id=a.user, rating=1, **said)
    kept = await world.admin.fetchrow(
        "SELECT tenant_id, rating FROM conversation_reviews WHERE id=$1", first["id"])
    assert (str(kept["tenant_id"]), kept["rating"]) == (a.tenant, 4)
