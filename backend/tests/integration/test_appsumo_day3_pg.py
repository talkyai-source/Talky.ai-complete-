"""License lifecycle, plan limits, usage shown to the buyer, contacts and campaigns (PostgreSQL).

The limit matrix runs in a transaction that is rolled back. The route tests use
the real routers and error handlers over committed rows that they remove again.
"""
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import UUID, uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI

from app.api.v1.dependencies import (
    CurrentUser, get_audit_logger, get_current_user, get_db_client, get_db_pool, get_db_read_pool,
)
from app.api.v1.endpoints import campaigns, contacts, inbound_campaigns, telephony_bridge
from app.api.v1.endpoints.rbac import tenant_users
from app.core import postgres_adapter
from app.core.db_utils import acquire_with_tenant
from app.core.error_handlers import register_error_handlers
from app.core.security import tenant_isolation
from app.domain.services.appsumo.account import account_view
from app.domain.services.appsumo.licenses import (
    Change, apply_change, claim, fingerprint, issue_ticket, publish,
)
from app.domain.services import team_invites
from app.domain.services.audit_logger import AuditLogger
from app.domain.services.call_guard import CallGuard
from app.domain.services.campaign_service import CampaignService
from app.domain.services.contact_permission import CONTACT_PERMISSION_STATEMENT_VERSION
from app.domain.services.minutes_quota import compute_minutes_status
from app.domain.services.telephony.inbound_admission import InboundAdmissionRequest, InboundAdmissionService
from tests.helpers.support_db import require_test_dsn, support_db as support_db  # restricted database role
from tests.integration.appsumo_store import meter_store
from tests.integration.test_appsumo_http import BASE, _details, _prepare, shop as shop
from tests.integration.test_appsumo_metering import _guard
from tests.integration.test_appsumo_pg import _bind, _refused, _tier, workspace_fixture as workspace_fixture
from tests.unit.test_inbound_admission import _Limiter

pytestmark = pytest.mark.integration

# tier: minutes, agents, seats, campaigns, calls at once
OFFER = {1: (60, 1, 1, 2, 1), 2: (150, 2, 2, 5, 1), 3: (300, 3, 3, 10, 1)}


def _offer_tier(n, mark="offer"):
    minutes, agents, users, campaign_slots, calls = OFFER[n]
    return _tier(n, version=f"{mark}-{n}", partner_plan_name=f"{mark} {n}", minutes=minutes, agents=agents,
                 users=users, campaigns=campaign_slots, concurrent_calls=calls, allow_topups=True)


def _change(kind, ms, tier, ref, *, old=None, mark="offer"):
    return Change(kind=kind, fingerprint=fingerprint(ref), previous=fingerprint(old) if old else None,
                  event_ms=1767225600000 + ms, purchased_at=datetime(2026, 1, 1, tzinfo=UTC),
                  tier=tier, partner_plan_name=f"{mark} {tier}")


async def _buy(conn, tier, ref, tenant, admin, *, mark="offer"):
    """Publish has happened: purchase, activate, then the owner confirms."""
    for kind, ms in (("purchase", 1), ("activate", 2)):
        assert await apply_change(conn, _change(kind, ms, tier, ref, mark=mark)) == "applied"
    ticket = await issue_ticket(conn, fingerprint(ref), "synthetic owner " + ref, tier, issued_at=100)
    assert await claim(conn, ticket, tenant, admin) == "bound"


async def _offer_workspace(deal, tier):
    db = deal.conn
    await publish(db, [_offer_tier(n) for n in OFFER])
    await db.execute("UPDATE tenant_users SET status='removed' WHERE user_id=$1 AND tenant_id=$2",
                     deal.member, deal.a)
    await _buy(db, tier, "offer-key", deal.a, deal.admin)
    await db.execute("UPDATE tenants SET allowance_anchor_at=now()-interval '1 day' WHERE id=$1", deal.a)


_SEAT = """INSERT INTO tenant_users(user_id,tenant_id,role_id,status)
           SELECT $1,$2,id,$3 FROM roles WHERE name='user'"""
_CAMPAIGN = "INSERT INTO campaigns(tenant_id,name,status) VALUES($1,'Example',$2) RETURNING id"
_DIAL = """INSERT INTO calls(tenant_id,campaign_id,phone_number,direction,status)
           VALUES($1,$2,'000','outbound','in_progress') RETURNING id"""


async def _person(db, tenant):
    user = uuid4()
    await db.execute("INSERT INTO user_profiles(id,email,tenant_id) VALUES($1,$2,$3)",
                     user, f"{user}@example.invalid", tenant)
    return user


async def _talk(db, tenant, campaign, seconds):
    await db.execute(
        """INSERT INTO calls(tenant_id,campaign_id,phone_number,duration_seconds,status,created_at)
           VALUES($1,$2,'000',$3,'completed',now()-interval '1 hour')""", tenant, campaign, seconds)


@pytest.mark.parametrize("tier", list(OFFER))
async def test_each_offer_tier_allows_exactly_its_limits(deal, monkeypatch, tier):
    db, tenant = deal.conn, deal.a
    minutes, agents, seats, campaign_slots, calls = OFFER[tier]
    await _offer_workspace(deal, tier)

    for _ in range(seats - 1):  # the owner holds one seat
        await db.execute(_SEAT, await _person(db, tenant), tenant, "active")
    await _refused(db, "deal_users", _SEAT, await _person(db, tenant), tenant, "active")

    running = [await db.fetchval(_CAMPAIGN, tenant, "running") for _ in range(agents)]
    drafts = [await db.fetchval(_CAMPAIGN, tenant, "draft") for _ in range(campaign_slots - agents)]
    await _refused(db, "deal_campaigns", _CAMPAIGN, tenant, "draft")
    await _refused(db, "deal_agents", "UPDATE campaigns SET status='running' WHERE id=$1", drafts[0])

    live = [await db.fetchval(_DIAL, tenant, running[0]) for _ in range(calls)]
    await _refused(db, "deal_concurrency", _DIAL, tenant, running[0])
    await db.execute("UPDATE calls SET status='failed',duration_seconds=0 WHERE id=ANY($1::uuid[])", live)

    status = await compute_minutes_status(db, str(tenant))
    assert (status.allocated, status.remaining_minutes, status.used_minutes) == (minutes, minutes, 0)
    async with meter_store("memory", tenant) as store:
        guard = _guard(deal, store, monkeypatch)
        assert (await CallGuard._check_minutes_quota(guard, str(tenant), lead_id="next")).passed
        await _talk(db, tenant, running[0], minutes * 60)
        refused = await CallGuard._check_minutes_quota(guard, str(tenant), lead_id="after")
        assert not refused.passed and refused.reason.startswith("minutes_quota_exhausted")

    before = (await account_view(db, tenant))["usage"]
    assert await apply_change(db, _change("purchase", 1, tier, "offer-key")) == "duplicate"
    assert await apply_change(db, _change("activate", 2, tier, "offer-key")) == "duplicate"
    assert (await account_view(db, tenant))["usage"] == before
    assert await db.fetchval("SELECT count(*) FROM appsumo_licenses WHERE tenant_id=$1", tenant) == 1


async def test_moving_up_two_tiers_and_back_down_keeps_used_minutes(deal):
    db, tenant = deal.conn, deal.a
    await _offer_workspace(deal, 1)
    campaign = await db.fetchval(_CAMPAIGN, tenant, "draft")

    async def meter():
        status = await compute_minutes_status(db, str(tenant))
        return status.allocated, status.used_minutes, status.remaining_minutes

    async def move(kind, ms, tier, ref, old):
        change = _change(kind, ms, tier, ref, old=old)
        assert await apply_change(db, change) == "applied"
        assert await apply_change(db, change) == "duplicate"

    await _talk(db, tenant, campaign, 40 * 60)
    assert await meter() == (60, 40, 20)
    await move("upgrade", 3, 2, "tier-two", "offer-key")
    assert await meter() == (150, 40, 110)
    await _talk(db, tenant, campaign, 70 * 60)
    await move("upgrade", 4, 3, "tier-three", "tier-two")
    assert await meter() == (300, 110, 190)
    await move("downgrade", 5, 2, "tier-two-again", "tier-three")
    assert await meter() == (150, 110, 40)


# -- usage shown to the buyer ------------------------------------------------

async def test_usage_counts_follow_the_limit_triggers(deal):
    db, tenant = deal.conn, deal.a
    assert (await account_view(db, tenant))["counts"] is None
    await _offer_workspace(deal, 2)
    assert (await account_view(db, tenant))["counts"] == {"users": 1, "agents": 0, "campaigns": 0, "calls": 0}

    await db.execute(_SEAT, await _person(db, tenant), tenant, "pending")
    await db.execute(_SEAT, await _person(db, tenant), tenant, "removed")
    first = await db.fetchval(_CAMPAIGN, tenant, "running")
    await db.execute(_CAMPAIGN, tenant, "scheduled")
    await db.execute(_CAMPAIGN, tenant, "paused")
    await db.execute(_CAMPAIGN, tenant, "deleted")
    await db.execute(_CAMPAIGN, deal.b, "running")
    await _talk(db, tenant, first, 60)
    await db.execute(
        """INSERT INTO calls(tenant_id,campaign_id,phone_number,status,is_test)
           VALUES($1,$2,'000','in_progress',true)""", tenant, first)
    await db.execute(_DIAL, tenant, first)
    at_limit = {"users": 2, "agents": 2, "campaigns": 3, "calls": 1}
    assert (await account_view(db, tenant))["counts"] == at_limit
    await _refused(db, "deal_users", _SEAT, await _person(db, tenant), tenant, "active")
    await _refused(db, "deal_concurrency", _DIAL, tenant, first)

    # After a downgrade the counts stay as they are, above the new limits.
    assert await apply_change(db, _change("downgrade", 3, 1, "smaller", old="offer-key")) == "applied"
    view = await account_view(db, tenant)
    assert view["counts"] == at_limit
    assert view["current"]["campaigns"] == 2 < view["counts"]["campaigns"]


@pytest.mark.parametrize("over", ["users", "agents", "campaigns"])
async def test_new_calls_are_refused_while_a_count_is_above_the_tier(deal, over):
    db, tenant = deal.conn, deal.a
    await _offer_workspace(deal, 2)
    running = await db.fetchval(_CAMPAIGN, tenant, "running")
    if over == "users":
        extra = await _person(db, tenant)
        await db.execute(_SEAT, extra, tenant, "active")
        undo = "UPDATE tenant_users SET status='removed' WHERE tenant_id=$1 AND user_id=$2", tenant, extra
    elif over == "agents":
        extra = await db.fetchval(_CAMPAIGN, tenant, "running")
        undo = "UPDATE campaigns SET status='paused' WHERE tenant_id=$1 AND id=$2", tenant, extra
    else:
        await db.execute(_CAMPAIGN, tenant, "draft")
        extra = await db.fetchval(_CAMPAIGN, tenant, "draft")
        undo = "UPDATE campaigns SET status='deleted' WHERE tenant_id=$1 AND id=$2", tenant, extra
    assert await apply_change(db, _change("downgrade", 3, 1, "smaller", old="offer-key")) == "applied"
    await _refused(db, "deal_" + over, _DIAL, tenant, running)
    await db.execute(*undo)
    assert await db.fetchval(_DIAL, tenant, running)


async def test_license_page_answer_carries_the_counts(shop, monkeypatch):
    await _prepare(shop)
    assert (await _details(shop))["counts"] is None
    bound = await shop.http.post(BASE + "/claim", headers={"Origin": "https://app.example.invalid"},
                                 json={"tenant_id": str(shop.tenant), "version": "sample-1"})
    assert bound.status_code == 200, bound.text
    await shop.conn.execute(_CAMPAIGN, shop.tenant, "running")
    # The rolled-back fixture's workspace has two members (owner and agent).
    counts = {"users": 2, "agents": 1, "campaigns": 1, "calls": 0}
    assert (await _details(shop))["counts"] == {**counts, "invitations": 0}

    # An open invitation holds a seat; asking the same person twice holds one.
    for email in ("one@example.invalid", "two@example.invalid", "two@example.invalid"):
        await team_invites.issue(shop.invite_cache, tenant_id=str(shop.tenant), email=email, role_name="user",
                                 invited_by=str(shop.admin), now=datetime.now(UTC))
    assert (await _details(shop))["counts"] == {**counts, "invitations": 2}

    async def unreachable(*_args, **_kwargs):
        raise ConnectionError("synthetic")

    monkeypatch.setattr(team_invites, "pending", unreachable)
    assert (await _details(shop))["counts"] == {**counts, "invitations": None}


# -- adding a removed member back --------------------------------------------

async def _add_member(deal, monkeypatch, role_name):
    db, tenant = deal.conn, deal.a

    @asynccontextmanager
    async def scoped(_pool, tenant_id):
        assert str(tenant_id) == str(tenant)
        async with db.transaction():
            yield db

    monkeypatch.setattr(tenant_users, "acquire_with_tenant", scoped)
    app = FastAPI()
    register_error_handlers(app)
    app.include_router(tenant_users.router, prefix="/rbac")
    audit = AuditLogger(None)
    app.dependency_overrides[get_current_user] = lambda: CurrentUser(
        str(deal.admin), "admin@example.invalid", str(tenant), "tenant_admin")
    app.dependency_overrides[get_db_client] = lambda: SimpleNamespace(pool=None)
    app.dependency_overrides[get_audit_logger] = lambda: audit
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
        return await http.post("/rbac/tenant-users", json={
            "user_id": str(deal.member), "tenant_id": str(tenant), "role_name": role_name})


async def test_adding_a_removed_member_back_into_a_full_workspace_is_a_409(deal, monkeypatch):
    db, tenant = deal.conn, deal.a
    await _bind(deal)  # two seats: the owner and one member
    await db.execute("UPDATE tenant_users SET status='removed' WHERE user_id=$1 AND tenant_id=$2",
                     deal.member, tenant)
    await db.execute(_SEAT, await _person(db, tenant), tenant, "active")

    response = await _add_member(deal, monkeypatch, "user")
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "deal_users"
    assert await db.fetchval("SELECT status FROM tenant_users WHERE user_id=$1 AND tenant_id=$2",
                             deal.member, tenant) == "removed"


async def test_a_present_member_of_a_full_workspace_can_get_another_role(deal, monkeypatch):
    db, tenant = deal.conn, deal.a
    await _bind(deal)  # two seats, both taken: the owner and this member
    row = "SELECT id, status, is_primary FROM tenant_users WHERE user_id=$1 AND tenant_id=$2"
    before = dict(await db.fetchrow(row, deal.member, tenant))
    assert before["status"] == "active"

    for role_name in ("tenant_admin", "user"):
        response = await _add_member(deal, monkeypatch, role_name)
        assert response.status_code == 201, response.text
        assert response.json()["role"]["name"] == role_name
    assert dict(await db.fetchrow(row, deal.member, tenant)) == before


# -- real routes over committed rows -----------------------------------------

@pytest_asyncio.fixture
async def live(support_db, monkeypatch):  # noqa: F811
    db = support_db
    tenant, admin = db.tenants["a"], db.users["a_admin"]
    mark = "d3-" + uuid4().hex[:8]
    monkeypatch.setattr(postgres_adapter, "_DATABASE_URL", require_test_dsn())
    monkeypatch.setattr("app.core.db.get_pool", lambda: db.pool)
    for router in (campaigns.router, contacts.router, inbound_campaigns.router):
        db.app.include_router(router, prefix="/api/v1")

    async def signed_in():
        tenant_isolation.set_current_tenant_id(str(tenant))
        return db.person("a_admin")

    db.app.dependency_overrides[get_current_user] = signed_in
    db.app.dependency_overrides[get_db_pool] = lambda: db.pool
    db.app.dependency_overrides[get_db_read_pool] = lambda: db.pool
    await db.owner.execute("SET app.bypass_rls = 'on'")
    await db.owner.execute(
        """INSERT INTO tenant_users(user_id,tenant_id,role_id,is_primary,status)
           SELECT $1,$2,id,true,'active' FROM roles WHERE name='tenant_admin'""", admin, tenant)

    async def buy(tier):
        await db.owner.execute("UPDATE tenants SET subscription_status='inactive' WHERE id=$1", tenant)
        async with acquire_with_tenant(db.pool, None) as conn:
            await publish(conn, [_offer_tier(tier, mark)])
            await _buy(conn, tier, mark, tenant, admin, mark=mark)

    async def request(method, path, **kwargs):
        transport = httpx.ASGITransport(app=db.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as http:
            return await http.request(method, "/api/v1" + path, **kwargs)

    async def campaign(status, direction="outbound"):
        return await db.owner.fetchval(
            """INSERT INTO campaigns(tenant_id,name,status,direction,system_prompt,voice_id)
               VALUES($1,'Example',$2,$3,'Answer politely.','example') RETURNING id""", tenant, status, direction)

    db.tenant, db.admin, db.mark, db.buy, db.request, db.campaign = tenant, admin, mark, buy, request, campaign
    try:
        yield db
    finally:
        await _clean(db.owner, tenant, mark)
        tenant_isolation.set_current_tenant_id(None)


async def _clean(owner, tenant, mark):
    async with owner.transaction():
        await owner.execute("SET LOCAL app.bypass_rls = 'on'")
        # An admitted call writes usage rows that are never deleted in normal use.
        await owner.execute("SET LOCAL session_replication_role = 'replica'")
        licenses = [r["id"] for r in await owner.fetch(
            "SELECT id FROM appsumo_licenses WHERE version LIKE $1", mark + "%")]
        await owner.execute(
            """DELETE FROM appsumo_claims WHERE fingerprint IN
               (SELECT fingerprint FROM appsumo_license_refs WHERE license_id=ANY($1))""", licenses)
        for table in ("appsumo_events", "appsumo_license_refs"):
            await owner.execute(f"DELETE FROM {table} WHERE license_id=ANY($1)", licenses)
        await owner.execute("DELETE FROM appsumo_licenses WHERE id=ANY($1)", licenses)
        await owner.execute("DELETE FROM appsumo_tiers WHERE version LIKE $1", mark + "%")
        await owner.execute(
            "DELETE FROM call_events WHERE call_id IN (SELECT id FROM calls WHERE tenant_id=$1)", tenant)
        for table in ("tenant_ai_configs", "tenant_telephony_concurrency_policies",
                      "inbound_usage_transactions", "calls", "inbound_did_assignments", "inbound_campaign_configs", "dialer_jobs", "leads",
                      "contact_lists", "campaigns", "tenant_sip_trunks", "tenant_phone_numbers"):
            await owner.execute(f"DELETE FROM {table} WHERE tenant_id=$1", tenant)


# -- a full agent limit ------------------------------------------------------

@pytest.mark.parametrize("contacts_waiting", [0, 1], ids=["no contacts", "one contact"])
async def test_starting_a_campaign_with_no_free_agent_slot_is_a_409(live, monkeypatch, contacts_waiting):
    await live.buy(1)
    await live.campaign("running")
    waiting = await live.campaign("draft")
    for _ in range(contacts_waiting):
        await live.owner.execute(
            "INSERT INTO leads(tenant_id,campaign_id,phone_number,status) VALUES($1,$2,'+12025550157','pending')",
            live.tenant, waiting)

    async def ready(*_args):
        return {"ready": True}

    monkeypatch.setattr(CampaignService, "_evaluate_outbound_readiness", ready)
    before = dict(await live.owner.fetchrow("SELECT status,started_at FROM campaigns WHERE id=$1", waiting))
    response = await live.request("POST", f"/campaigns/{waiting}/start")
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "deal_agents"
    assert dict(await live.owner.fetchrow(
        "SELECT status,started_at FROM campaigns WHERE id=$1", waiting)) == before
    # It is refused before one call is prepared.
    jobs = "SELECT status FROM dialer_jobs WHERE campaign_id=$1"
    assert await live.owner.fetch(jobs, waiting) == []

    # The slot was taken after that question: the calls already prepared are taken back.
    async def not_asked(*_args):
        return None

    monkeypatch.setattr("app.domain.services.appsumo.admission.refuse_full_start", not_asked)
    late = await live.request("POST", f"/campaigns/{waiting}/start")
    assert (late.status_code, late.json()["error"]["code"]) == (409, "deal_agents")
    assert [r["status"] for r in await live.owner.fetch(jobs, waiting)] == ["cancelled"] * contacts_waiting


async def _inbound_route(live, campaign, status):
    owner, tenant = live.owner, live.tenant
    phone, trunk, config, assignment = (uuid4() for _ in range(4))
    did = "+1202555" + str(uuid4().int % 10_000).zfill(4)
    await owner.execute(
        """INSERT INTO tenant_phone_numbers(id,tenant_id,e164,status,verification_method,verified_at)
           VALUES($1,$2,$3,'verified','manual_admin',now())""", phone, tenant, did)
    await owner.execute(
        """INSERT INTO tenant_sip_trunks(id,tenant_id,trunk_name,sip_domain,direction,is_active,
               live_registration_status,live_status_checked_at)
           VALUES($1,$2,'Example line','sip.example.invalid','inbound',true,'loaded',now())""", trunk, tenant)
    await owner.execute(
        """INSERT INTO inbound_campaign_configs(id,tenant_id,campaign_id,name,status,config_checksum)
           VALUES($1,$2,$3,'Example desk',$4,$5)""", config, tenant, campaign, status, "a" * 64)
    await owner.execute(
        """INSERT INTO inbound_did_assignments(id,tenant_id,phone_number_id,campaign_id,config_id,
               sip_trunk_id,canonical_did,status,version,valid_from)
           VALUES($1,$2,$3,$4,$5,$6,$7,$8,1,now()-interval '1 minute')""",
        assignment, tenant, phone, campaign, config, trunk, did,
        "active" if status == "active" else "paused")
    return SimpleNamespace(config=config, did=did)


async def test_activating_an_inbound_campaign_with_no_free_agent_slot_is_a_409(live):
    await live.buy(1)
    await live.campaign("running")
    waiting = await live.campaign("draft", "inbound")
    route = await _inbound_route(live, waiting, "draft")
    response = await live.request("POST", f"/inbound-campaigns/{route.config}/activate",
                                  json={"expected_version": 1}, headers={"Idempotency-Key": str(uuid4())})
    assert response.status_code == 409, response.text
    assert response.json()["error"]["code"] == "deal_agents"
    assert await live.owner.fetchval("SELECT status FROM campaigns WHERE id=$1", waiting) == "draft"
    assert await live.owner.fetchval(
        "SELECT status FROM inbound_campaign_configs WHERE id=$1", route.config) == "draft"


@pytest.mark.parametrize("used,allowed", [(59, True), (67, False)], ids=["minutes left", "all used"])
async def test_an_incoming_call_is_refused_before_answer_once_every_minute_is_used(live, used, allowed):
    await live.buy(1)  # 60 included minutes
    await live.owner.execute(
        "INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',5)", live.tenant)
    await live.owner.execute(
        "UPDATE tenants SET allowance_anchor_at=now()-interval '1 day' WHERE id=$1", live.tenant)
    campaign = await live.campaign("running", "inbound")
    route = await _inbound_route(live, campaign, "active")
    await live.owner.execute(
        """INSERT INTO tenant_inbound_controls(tenant_id,inbound_enabled) VALUES($1,true)
           ON CONFLICT(tenant_id) DO UPDATE SET inbound_enabled=true""", live.tenant)
    await live.owner.execute(
        "INSERT INTO tenant_telephony_concurrency_policies(tenant_id,policy_name) VALUES($1,'Example')",
        live.tenant)
    await live.owner.execute(
        """INSERT INTO tenant_ai_configs(tenant_id,llm_provider,llm_model,stt_provider,stt_model,
               tts_provider,tts_model,tts_voice_id)
           VALUES($1,'groq','example','deepgram','example','cartesia','example','example')""", live.tenant)
    platform = await live.owner.fetchval("SELECT inbound_enabled FROM platform_runtime_controls WHERE id=1")
    await live.owner.execute("UPDATE platform_runtime_controls SET inbound_enabled=true WHERE id=1")
    await live.owner.execute(
        """INSERT INTO calls(tenant_id,campaign_id,phone_number,direction,duration_seconds,status,created_at)
           VALUES($1,$2,'000','inbound',$3,'completed',now()-interval '1 hour')""", live.tenant, campaign, used * 60)
    try:
        decision = await InboundAdmissionService(live.pool, _Limiter()).admit(InboundAdmissionRequest(
            provider="asterisk", provider_call_id="example-" + uuid4().hex, called_did=route.did,
            caller_ani="anonymous", reservation_seconds=90))
    finally:
        await live.owner.execute("UPDATE platform_runtime_controls SET inbound_enabled=$1 WHERE id=1", platform)
    assert decision.allowed is allowed, decision.reason
    if not allowed:
        assert decision.reason == "insufficient_minutes" and decision.usage_reservation_id is None


# -- contacts and campaigns: what is saved equals what was sent --------------

_PERMISSION = {"basis": "express_consent", "source": "Local test with synthetic contacts only",
               "permission_date": "2026-03-14", "statement_version": CONTACT_PERMISSION_STATEMENT_VERSION}
_SAVED = ("first_name", "last_name", "email", "phone_number", "company_name", "job_title", "custom_fields")


async def _saved_contacts(live, campaign):
    rows = await live.owner.fetch(
        f"SELECT {','.join(_SAVED)} FROM leads WHERE tenant_id=$1 AND campaign_id=$2 ORDER BY phone_number",
        live.tenant, campaign)
    saved = [dict(row) for row in rows]
    for row in saved:
        if isinstance(row["custom_fields"], str):
            row["custom_fields"] = json.loads(row["custom_fields"])
    return saved


async def test_uploaded_and_typed_contacts_are_saved_as_sent(live):
    campaign = await live.campaign("draft")
    sheet = ("first_name,last_name,email,phone_number,company_name,job_title,Favourite day\n"
             "Robin,Miles,robin@example.com,+12025550157,Example Store,Manager,Tuesday\n"
             "Ana,O'Neil,ana.oneil@example.com,+12025550158,\"Store, The\",Owner,Friday\n")
    uploaded = await live.request(
        "POST", f"/contacts/campaigns/{campaign}/upload?default_country=US",
        data={"permission_" + key if key in ("basis", "source", "statement_version") else key: value
              for key, value in _PERMISSION.items()},
        files={"file": ("contacts.csv", sheet.encode("utf-8"), "text/csv")})
    assert uploaded.status_code == 200, uploaded.text
    assert uploaded.json()["imported"] == 2 and uploaded.json()["field_errors"] == []
    typed = {"first_name": "Zoë", "last_name": "Müller", "email": "zoe@example.com",
             "phone_number": "+12025550159", "company_name": "Example Desk", "job_title": "Buyer",
             "custom_fields": {"Favourite day": "Monday"}}
    path = f"/campaigns/{campaign}/contacts"
    added = await live.request("POST", path, json={**typed, "permission": _PERMISSION})
    assert added.status_code == 200, added.text

    expected = [
        {"first_name": "Robin", "last_name": "Miles", "email": "robin@example.com",
         "phone_number": "+12025550157", "company_name": "Example Store", "job_title": "Manager",
         "custom_fields": {"Favourite day": "Tuesday", "company": "Example Store"}},
        {"first_name": "Ana", "last_name": "O'Neil", "email": "ana.oneil@example.com",
         "phone_number": "+12025550158", "company_name": "Store, The", "job_title": "Owner",
         "custom_fields": {"Favourite day": "Friday", "company": "Store, The"}},
        typed,
    ]
    assert await _saved_contacts(live, campaign) == expected

    again = await live.request("POST", path, json={**typed, "first_name": "Other", "permission": _PERMISSION})
    assert again.status_code == 409, again.text
    assert await _saved_contacts(live, campaign) == expected


async def test_schedule_and_status_are_saved_as_sent(live, monkeypatch):
    from app.api.v1.endpoints.ai_options import _english_google_voices

    await live.buy(1)  # a start needs minutes and a free agent slot
    draft = {"name": "Buyer support", "persona_type": "customer_support", "agent_names": ["Sam"],
             "company_name": "Example Store", "knowledge_driven": True, "tts_provider": "google",
             "voice_id": _english_google_voices()[0].id, "pipeline_mode": "cascaded",
             "system_prompt": "Ask what the caller needs."}
    schedule = {"timezone": "Europe/London", "time_window_start": "09:30", "time_window_end": "17:00",
                "allowed_days": [0, 2, 4], "ignore_schedule": False}
    created = await live.request("POST", "/campaigns/", json={**draft, "calling_schedule": schedule})
    assert created.status_code == 200, created.text
    campaign = created.json()["campaign"]["id"]
    path = f"/campaigns/{campaign}"

    async def saved_schedule():
        stored = await live.owner.fetchval("SELECT calling_config FROM campaigns WHERE id=$1", UUID(campaign))
        stored = json.loads(stored) if isinstance(stored, str) else stored
        shown = (await live.request("GET", path)).json()["campaign"]["calling_config"]
        shown = json.loads(shown) if isinstance(shown, str) else shown
        return {k: stored.get(k) for k in schedule}, {k: shown.get(k) for k in schedule}

    assert await saved_schedule() == (schedule, schedule)
    changed = {"timezone": "America/New_York", "time_window_start": "10:00", "time_window_end": "18:45",
               "allowed_days": [1, 3, 5], "ignore_schedule": True}
    edited = await live.request("PUT", path, json={**draft, "calling_schedule": changed})
    assert edited.status_code == 200, edited.text
    schedule = changed
    assert await saved_schedule() == (changed, changed)

    async def ready(*_args):
        return {"ready": True}

    async def no_live_calls(*_args, **_kwargs):
        return {"status": "confirmed", "total_selected": 0, "confirmed": 0, "deferred": 0}

    monkeypatch.setattr(CampaignService, "_evaluate_outbound_readiness", ready)
    monkeypatch.setattr(telephony_bridge, "hangup_calls_for_campaign", no_live_calls)
    for action, status in (("start", "running"), ("pause", "paused"), ("start", "running"), ("stop", "stopped")):
        response = await live.request("POST", f"{path}/{action}")
        assert response.status_code == 200, (action, response.text)
        assert await live.owner.fetchval("SELECT status FROM campaigns WHERE id=$1", UUID(campaign)) == status
        assert (await live.request("GET", path)).json()["campaign"]["status"] == status
    assert await saved_schedule() == (changed, changed)
