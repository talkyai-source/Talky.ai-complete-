"""Fresh buyer and returning buyer over the configured application.

Run alone on a new, throwaway, fully migrated database. The ASGI app uses a
real PostgreSQL pool, cookies and normal permission checks. The inbox, Redis,
partner responses, voice generation, document enrichment and carrier
readiness are simulated. Test calls use silent audio. The phone call and
local recording are fixtures. No worker dials.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import socket
import threading
import wave
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import UUID, uuid4

import asyncpg
import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import rsa
from fakeredis.aioredis import FakeRedis

from app.domain.services.appsumo import oidc
from app.domain.services.appsumo.licenses import publish
from scripts.verify_admin_runtime_privileges import contract
from tests.integration.test_appsumo_http import API, BASE, FRONTEND, _prepare
from tests.integration.test_appsumo_pg import _tier
from tests.unit.test_appsumo_oidc import _identity, _jwk

pytestmark = pytest.mark.integration


def _target():
    dsn = os.environ.get("TEST_BUYER_DATABASE_URL")
    if not dsn:
        pytest.skip("Needs an isolated empty local buyer database")
    target = urlsplit(dsn)
    if (target.scheme != "postgresql" or target.hostname != "127.0.0.1" or target.query or target.fragment
            or not re.fullmatch(r"/launch_buyer_[0-9a-f]{32}_test", target.path)
            or dsn != os.environ.get("DATABASE_URL") or dsn != os.environ.get("TEST_DATABASE_URL")):
        raise RuntimeError("Use a new isolated local database")
    root = Path(__file__).resolve().parents[2]
    if (root / ".env").exists() or (root / "app/.env").exists():
        raise RuntimeError("Use a clean checkout")
    return dsn


@pytest_asyncio.fixture
async def buyers(monkeypatch, tmp_path):
    dsn = _target()
    allowed = urlsplit(dsn).port or 5432
    # Windows event loops use an ephemeral loopback pair to wake up worker
    # threads. Permit only that operation in the thread creating the pair.
    wakeup = threading.local()
    pair = socket.socketpair

    def local_pair(*args, **kwargs):
        wakeup.opening = True
        try:
            return pair(*args, **kwargs)
        finally:
            wakeup.opening = False

    monkeypatch.setattr(socket, "socketpair", local_pair)
    for method in ("connect", "connect_ex"):
        original = getattr(socket.socket, method)

        def local_only(sock, address, _call=original):
            loopback = isinstance(address, tuple) and address[0] in {"127.0.0.1", "::1"}
            if not loopback or (address[:2] != ("127.0.0.1", allowed) and not getattr(wakeup, "opening", False)):
                pytest.fail("Unexpected network connection in a local buyer test")
            return _call(sock, address)

        monkeypatch.setattr(socket.socket, method, local_only)
    material = secrets.token_urlsafe(32)
    for field, value in {
        "ENVIRONMENT": "test", "CORS_ORIGINS": json.dumps([FRONTEND]), "FRONTEND_URL": FRONTEND,
        "API_BASE_URL": API, "SESSION_COOKIE_SECURE": "true", "AUTH_COOKIE_SAMESITE": "lax",
        "APPSUMO_ENABLED": "true", "APPSUMO_INTAKE_ENABLED": "true", "APPSUMO_PRODUCT_ID": "39", "APPSUMO_PRIVATE_KEY": material,
        "APPSUMO_CLIENT_ID": "example", "APPSUMO_CLIENT_SECRET": secrets.token_urlsafe(32),
        "AUTH_TURNSTILE_REQUIRED": "false", "CAMPAIGN_KNOWLEDGE_ENABLED": "true",
        "PG_ADAPTER_REUSE_CONNECTIONS": "false",
        "CONTACT_PERMISSION_REQUIRED": "true",
        "LOCAL_RECORDINGS_DIR": str(tmp_path), "RECORDING_RETENTION_PURGE_ENABLED": "true",
    }.items():
        monkeypatch.setenv(field, value)
    for field in list(os.environ):
        if field.startswith(("PLATFORM_SIP_", "SMTP_", "SENTRY_", "TWILIO_")) or field == "AUTH_COOKIE_DOMAIN":
            monkeypatch.delenv(field)
    from app.core.config import get_settings
    get_settings.cache_clear()
    from app.api.v1 import dependencies
    from app.api.v1.endpoints.auth import password_reset, signup
    from app.api.v1.endpoints.rbac import tenant_invites
    from app.core import container, db, postgres_adapter
    from app.core.postgres_adapter import Client
    from app.main import app
    from app.services.scripts.knowledge import ingest_service
    from app.services.scripts.knowledge.enricher import NodeEnrichment

    assert not app.dependency_overrides
    owner = await asyncpg.connect(dsn, timeout=5, command_timeout=15)
    role = "buyer_http_" + uuid4().hex
    created = False
    pool = None
    cache = FakeRedis(decode_responses=True)
    mailbox = {}

    async def receive(**msg):
        assert msg["recipient_email"].endswith("@example.com") and msg["expires_in_minutes"] > 0
        mailbox[msg["recipient_email"]] = msg["code"]
        return True

    async def send_invite(**msg):
        assert msg["recipient_email"].endswith("@example.com")
        invites.append((msg["recipient_email"], msg["token"]))
        return True

    invites = []
    mail = SimpleNamespace(send_signup_code_email=receive, send_password_reset_email=receive,
                           send_team_invite_email=send_invite)
    monkeypatch.setattr(tenant_invites, "get_email_service", lambda: mail)
    monkeypatch.setattr(signup, "get_email_service", lambda: mail)
    monkeypatch.setattr(password_reset, "get_email_service", lambda: mail)

    async def enrich(nodes):
        return [NodeEnrichment(summary="Opening days", voice_answer="Tuesdays", keywords=["hours", "Tuesday"])
                for _ in nodes]

    monkeypatch.setattr(ingest_service, "enrich_nodes", enrich)
    signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    exchange = oidc.exchange
    shop = SimpleNamespace(signing_material=material, conn=owner, contacts=[], nonce=None, license_key=str(uuid4()),
                           app=app, mailbox=mailbox, cache=cache, media=tmp_path, invites=invites)

    def provider(request):
        shop.contacts.append(request.url.path)
        if str(request.url) == oidc.ISSUER + "/jwks":
            return httpx.Response(200, json={"keys": [_jwk(signer)]})
        assert str(request.url) == oidc.ISSUER + "/token"
        return httpx.Response(200, json={
            "id_token": _identity(signer, shop.nonce), "scope": "openid email profile appsumo:licenses",
            "appsumo_redemption": {"product_id": 39, "license_key": shop.license_key, "status": "active", "tier": 1},
        })

    async def offline(*args):
        return await exchange(*args, transport=httpx.MockTransport(provider))

    monkeypatch.setattr(oidc, "exchange", offline)
    try:
        assert await owner.fetchval("SELECT current_database()") == urlsplit(dsn).path[1:]
        assert not await owner.fetchval("SELECT EXISTS(SELECT 1 FROM user_profiles) OR EXISTS(SELECT 1 FROM tenants)")
        await owner.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        created = True
        await owner.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await owner.execute(f'GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO "{role}"')
        await owner.execute(f'GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"')
        adapter_url = dsn + "?role=" + role
        probe = await asyncpg.connect(adapter_url, timeout=4)
        try:
            assert await probe.fetchval("SELECT current_user") == role
        finally:
            await probe.close()
        monkeypatch.setattr(postgres_adapter, "_DATABASE_URL", adapter_url)

        async def setup(conn):
            await conn.execute(f'SET ROLE "{role}"')

        pool = await asyncpg.create_pool(dsn, init=db._register_jsonb_codecs, setup=setup,
                                         min_size=1, max_size=5, command_timeout=12)
        async with pool.acquire() as conn, conn.transaction():
            assert not await conn.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
            await conn.execute("SET LOCAL app.bypass_rls='on'")
            await publish(conn, [_tier(users=2)])
        # Runtime needs fewer rights than the catalog publisher. Prove the
        # expanded preflight covers the new tables under these exact grants.
        operations = contract(appsumo=True)["tables"]
        for name in (
            "appsumo_claims",
            "appsumo_events",
            "appsumo_license_refs",
            "appsumo_licenses",
            "appsumo_oauth_states",
            "appsumo_signouts",
            "appsumo_logout_receipts",
            "appsumo_tiers",
            "supplier_charge_statements",
            "tenant_supplier_charges",
        ):
            await owner.execute(f'REVOKE ALL ON public."{name}" FROM "{role}"')
            if name in operations:
                permitted = ",".join(operations[name]["operations"])
                await owner.execute(f'GRANT {permitted} ON public."{name}" TO "{role}"')
        async with pool.acquire() as conn:
            assert not await conn.fetchval("SELECT has_table_privilege('public.appsumo_tiers','INSERT')")
            assert not await conn.fetchval("SELECT has_table_privilege('public.tenant_supplier_charges','INSERT')")
        local = container.ServiceContainer()
        local._db_pool = pool
        local._db_client = Client(pool)
        local._redis = cache
        await local._initialize_queue_service()
        assert local.queue_service._redis is cache
        local._initialized = True
        monkeypatch.setattr(container, "_container", local)
        monkeypatch.setattr(db, "_pool", pool)
        monkeypatch.setattr(db, "_read_pool", None)
        monkeypatch.setattr(dependencies, "_audit_logger_service", None)
        monkeypatch.setattr(dependencies, "_suspension_service_instance", None)
        yield shop
    finally:
        try:
            audit = dependencies._audit_logger_service
            if audit:
                await asyncio.wait_for(audit.aclose(), 10)
            await cache.aclose()
            if pool:
                await asyncio.wait_for(pool.close(), 15)
        finally:
            get_settings.cache_clear()
            try:
                if created:
                    await owner.execute(f'DROP OWNED BY "{role}"')
                    await owner.execute(f'DROP ROLE "{role}"')
            finally:
                await owner.close()


@asynccontextmanager
async def _browser(shop, number):
    transport = httpx.ASGITransport(app=shop.app, client=(f"192.0.2.{number}", 52804))
    async with httpx.AsyncClient(transport=transport, base_url=API, headers={
        "Origin": FRONTEND, "User-Agent": "Synthetic buyer browser",
    }) as client:
        yield client


async def _post(http, path, body, expected=200):
    response = await http.post("/api/v1/" + path, json=body)
    assert response.status_code == expected, f"{path} returned {response.status_code}"
    return response


async def _signup(shop, http, name):
    from app.api.v1.endpoints.auth.signup import _signup_redis_key

    email = uuid4().hex + "@example.com"
    phrase = secrets.token_urlsafe(25) + "!8aB"
    legal = await http.get("/api/v1/auth/legal-versions")
    assert legal.status_code == 200
    await _post(http, "auth/signup/start", {"email": email, "name": "Example Buyer", "business_name": name})
    code = shop.mailbox.pop(email)
    assert 0 < await shop.cache.ttl(_signup_redis_key(email)) <= 900
    wrong = ("1" if code[0] != "1" else "0") + code[1:]
    await _post(http, "auth/signup/verify-code", {"email": email, "code": wrong}, 400)
    await _post(http, "auth/signup/verify-code", {"email": email, "code": code})
    body = {"email": email, "code": code, "password": phrase, "confirm_password": phrase}
    if legal.json()["required"]:
        body.update({field: legal.json()[field] for field in ("terms_version", "privacy_version")})
    result = (await _post(http, "auth/signup/complete", body)).json()
    await _post(http, "auth/signup/complete", body, 400)
    assert result["role"] == "tenant_admin"
    tenant, user = UUID(result["tenant_id"]), UUID(result["user_id"])
    assert await shop.conn.fetchval(
        """SELECT count(*) FROM user_profiles p JOIN tenant_users m ON p.id=m.user_id AND p.tenant_id=m.tenant_id
             JOIN tenants t ON m.tenant_id=t.id
            WHERE p.id=$1 AND m.tenant_id=$2 AND m.status='active' AND p.is_verified
              AND p.email_verified_at IS NOT NULL AND t.plan_id IS NULL AND t.minutes_allocated=0""", user, tenant) == 1
    assert {c.name for c in http.cookies.jar} >= {"talky_at", "talky_rt", "talky_sid"}
    return SimpleNamespace(user=user, tenant=tenant, email=email, phrase=phrase)


async def _activate(shop, client, account, other):
    view = await client.get(BASE)
    assert view.status_code == 200
    preview = view.json()
    assert preview["owner"] and preview["recent_sign_in"] and preview["status"] == "none"
    assert preview["pending"]["version"] == "sample-1" and preview["pending"]["minutes"] == 10
    assert preview["tenant_id"] == str(account.tenant)
    assert str(other.tenant) not in view.text and shop.license_key not in view.text
    await _post(client, "billing/appsumo/claim", {"tenant_id": str(other.tenant), "version": "sample-1"}, 403)
    body = {"tenant_id": str(account.tenant), "version": "sample-1"}
    confirmed = await _post(client, "billing/appsumo/claim", body)
    assert confirmed.json() == {"result": "bound"}
    assert oidc.CLAIM not in client.cookies
    result = (await client.get(BASE)).json()
    assert result["usage"]["remaining_minutes"] == 10
    assert result["current"]["tier"] == 1 and result["status"] == "active"


async def _recover(shop, http, account):
    from app.api.v1.endpoints.auth.password_reset import _reset_redis_key

    async with _browser(shop, 211) as fresh:
        unknown = await _post(fresh, "auth/forgot-password", {"email": "no-such-buyer@example.com"})
        sent = await _post(fresh, "auth/forgot-password", {"email": account.email})
        assert unknown.json() == sent.json() and set(shop.mailbox) == {account.email}
        code = shop.mailbox.pop(account.email)
        replacement = secrets.token_urlsafe(27) + "!4zZ"
        change = {"email": account.email, "code": code, "new_password": replacement, "confirm_password": replacement}
        pending = _reset_redis_key(account.email)
        assert 0 < await shop.cache.ttl(pending) <= 900
        assert await shop.cache.expire(pending, 0)
        await _post(fresh, "auth/reset-password", change, 400)
        assert (await http.get("/api/v1/auth/me")).status_code == 200
        await _post(fresh, "auth/forgot-password", {"email": account.email})
        change["code"] = shop.mailbox.pop(account.email)
        await _post(fresh, "auth/reset-password", change)
        await _post(fresh, "auth/reset-password", change, 400)
        assert (await http.get("/api/v1/auth/me")).status_code == 401
        assert (await http.post("/api/v1/auth/refresh")).status_code == 401
        await _post(fresh, "auth/login", {"email": account.email, "password": account.phrase}, 401)
        await _post(fresh, "auth/login", {"email": account.email, "password": replacement})
        account.phrase = replacement
        me = await fresh.get("/api/v1/auth/me")
        assert me.status_code == 200 and me.json()["id"] == str(account.user)
        current = (await fresh.get(BASE)).json()
        assert current["status"] == "active" and current["usage"]["remaining_minutes"] == 10


@pytest.mark.asyncio
async def test_two_paid_buyer_journeys_without_checkout_or_shared_sessions(buyers):
    shop = buyers
    async with _browser(shop, 201) as first, _browser(shop, 202) as returning:
        shop.http = first
        await _prepare(shop)
        a = await _signup(shop, first, "First workspace")
        b = await _signup(shop, returning, "Second workspace")
        assert a.tenant != b.tenant and a.user != b.user
        await _activate_with_invites(shop, first, returning, a, b)
        assert (await returning.get(BASE)).json()["status"] == "none"
        assert (await returning.get("/api/v1/admin/tenants")).status_code == 403
        outside = await returning.get("/api/v1/rbac/tenant-users", params={"tenant_id": str(a.tenant)})
        assert outside.status_code == 403 and a.email not in outside.text
        await _recover(shop, first, a)
        shop.license_key = str(uuid4())
        shop.contacts.clear()
        shop.http = returning
        await _prepare(shop)
        await _activate(shop, returning, b, a)
        assert await shop.conn.fetchval("SELECT count(*) FROM appsumo_licenses WHERE state='active'") == 2
        async with _browser(shop, 207) as a_viewer:
            await _post(a_viewer, "auth/login", {"email": a.email, "password": a.phrase})
            await _campaign_and_calls(shop, returning, a_viewer, b)
        for table in ("billing_checkout_attempts", "topup_orders", "subscriptions", "paypal_subscriptions"):
            assert not await shop.conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM {table})")


async def _activate_with_invites(shop, client, other, account, other_account):
    """Pending invitations count once. An invite must never promise a nonexistent seat."""
    path = "rbac/tenant-invites"
    friend = {"email": uuid4().hex + "@example.com", "role_name": "agent"}
    spare = {"email": uuid4().hex + "@example.com", "role_name": "agent"}
    first = (await _post(client, path, friend, 201)).json()
    second = (await _post(client, path, spare, 201)).json()
    assert first["email_sent"] and second["email_sent"]
    body = {"tenant_id": str(account.tenant), "version": "sample-1"}
    excess = await _post(client, "billing/appsumo/claim", body, 409)
    assert "deal_users" in excess.text and oidc.CLAIM in client.cookies
    assert (await client.get(BASE)).json()["status"] == "none"
    link = "/api/v1/" + path + "/" + second["id"]
    assert (await other.delete(link)).status_code == 404
    assert (await client.delete(link)).status_code == 200
    await _activate(shop, client, account, other_account)
    denied = await _post(client, path, spare, 409)
    assert "deal_users" in denied.text and len(shop.invites) == 2
    replacement = (await _post(client, path, friend, 201)).json()
    assert replacement["id"] != first["id"] and replacement["email_sent"]
    pending = (await client.get("/api/v1/" + path)).json()
    assert [item["id"] for item in pending] == [replacement["id"]]
    assert not (await other.get("/api/v1/" + path)).json()
    async with _browser(shop, 204) as guest:
        for _, old_token in shop.invites[:2]:
            await _post(guest, "auth/invites/preview", {"token": old_token}, 410)
        token = shop.invites[-1][1]
        preview = await _post(guest, "auth/invites/preview", {"token": token})
        assert preview.json()["email"] == friend["email"]
        phrase = secrets.token_urlsafe(30) + "!8aB"
        join = {"name": "Example Agent", "token": token, "password": phrase, "confirm_password": phrase}
        legal = (await guest.get("/api/v1/auth/legal-versions")).json()
        if legal["required"]:
            join.update({key: legal[key] for key in ("terms_version", "privacy_version")})
        await _post(guest, "auth/invites/accept", join)
        await _post(guest, "auth/invites/preview", {"token": token}, 410)
    assert (await client.get("/api/v1/" + path)).json() == []
    assert "deal_users" in (await _post(client, path, spare, 409)).text
    assert len(shop.invites) == 3
    assert await shop.conn.fetchval(
        "SELECT count(*) FROM tenant_users WHERE tenant_id=$1 AND status='active'", account.tenant) == 2
    assert not await shop.conn.fetchval("SELECT 1 FROM user_profiles WHERE email=$1", spare["email"])


async def _campaign_and_calls(shop, client, other, account):
    from app.api.v1.endpoints.ai_options import _english_google_voices

    first, second = _english_google_voices()[:2]
    draft = {"name": "Buyer support", "persona_type": "customer_support", "agent_names": ["Sam"],
             "company_name": "Example Store", "knowledge_driven": True, "tts_provider": "google",
             "voice_id": first.id, "pipeline_mode": "cascaded", "system_prompt": "Ask what the caller needs."}
    created = (await _post(client, "campaigns/", draft)).json()["campaign"]
    assert created["voice_id"] == first.id
    campaign = "/api/v1/campaigns/" + created["id"]
    edited = dict(draft, voice_id=second.id, system_prompt="Confirm the caller's preferred opening day.",
                  expected_updated_at=created["updated_at"])
    changed = await client.put(campaign, json=edited)
    assert changed.status_code == 200
    foreign = await other.put(campaign, json={**edited, "name": "Blocked rename"})
    assert foreign.status_code == 404
    assert (await other.get(campaign)).status_code == 404
    saved = (await client.get(campaign)).json()["campaign"]
    assert saved["name"] == draft["name"] and saved["voice_id"] == second.id
    assert saved["system_prompt"] == edited["system_prompt"]
    document = b"# Hours\n\nOur only opening day is Tuesday. The desk accepts appointments until three."
    uploaded = await client.post(campaign + "/knowledge", files={"file": ("hours.md", document, "text/markdown")})
    assert uploaded.status_code == 200
    mine = await client.get(campaign + "/knowledge")
    assert mine.status_code == 200 and mine.json()["tree"] and "hours.md" in mine.text and "Tuesday" in mine.text
    denied = await other.get(campaign + "/knowledge")
    assert denied.status_code == 404 and "Tuesday" not in denied.text
    await _post(client, "campaigns/", {**draft, "name": "Last campaign slot"})
    excess = await _post(client, "campaigns/", {**draft, "name": "Refused"}, 409)
    assert excess.json()["error"]["code"] == "deal_campaigns"
    assert "campaign slots" in excess.json()["error"]["message"] and "no-store" in excess.headers["Cache-Control"]
    copied = await _post(client, "campaigns/" + created["id"] + "/duplicate", None, 409)
    assert copied.json()["error"]["code"] == "deal_campaigns"
    assert await shop.conn.fetchval("SELECT count(*) FROM campaigns WHERE tenant_id=$1", account.tenant) == 2
    agent_key = UUID(created["id"])
    lead_id = await _campaign_contacts(shop, client, other, account, agent_key)
    await _campaign_controls(shop, client, other, account, agent_key)
    await _browser_test_socket(shop, client, other, account, agent_key)
    call_id = await shop.conn.fetchval(
        """INSERT INTO calls(tenant_id,campaign_id,lead_id,phone_number,status,started_at,ended_at,
                            answered_at,duration_seconds,transcript,summary,outcome)
           VALUES($1,$2,$3,'+12025550157','completed',now()-interval '45 seconds',now(),
                  now()-interval '42 seconds',42,'Synthetic Tuesday appointment','Synthetic appointment','answered')
           RETURNING id""", account.tenant, agent_key, lead_id)
    call_path = "/api/v1/calls/" + str(call_id)
    for suffix in ("", "/transcript?format=text", "/events", "/legs"):
        owned = await client.get(call_path + suffix)
        assert owned.status_code == 200, suffix
        if "transcript" in suffix:
            assert owned.json()["transcript"] == "Synthetic Tuesday appointment"
        denied = await other.get(call_path + suffix)
        assert denied.status_code == 404 and "Tuesday" not in denied.text and "5550157" not in denied.text
    history = await client.get("/api/v1/calls/")
    outside = await other.get("/api/v1/calls/")
    assert history.status_code == outside.status_code == 200
    assert str(call_id) in history.text and str(call_id) not in outside.text and "5550157" not in outside.text
    await _workflows(client, other, call_path)
    await _captured_contacts(client, other, call_path)
    await _media(shop, client, other, account, call_id)


async def _browser_test_socket(shop, client, other, account, key):
    """Use actual authentication, campaign configuration, audio transport, transcript writes and teardown."""
    from app.api.v1.endpoints.ai_options._shared import _fetch_tenant_config
    from app.core.container import get_container
    from app.core.db_utils import acquire_with_tenant
    from app.domain.models.voice_contract import generate_talklee_call_id
    from app.domain.services.tenant_ai_config_resolver import get_tenant_ai_config_resolver
    from app.domain.services.transcript_service import TranscriptService
    from app.domain.services.voice_tuning import get_voice_tuning_resolver
    from app.infrastructure.telephony.browser_media_gateway import BrowserMediaGateway
    from app.services.scripts import call_transcript_persister

    pool = get_container().db_pool
    incoming = bytes(3200)
    outgoing = bytes(3840)
    created, ended, summaries = [], [], []
    fail_provider = True

    async def lookup(tenant_id):
        async with acquire_with_tenant(pool, tenant_id) as conn:
            return await _fetch_tenant_config(conn, tenant_id)

    async def tuning(tenant_id):
        async with acquire_with_tenant(pool, tenant_id) as conn:
            return await conn.fetchval("SELECT voice_tuning FROM tenant_ai_configs WHERE tenant_id=$1", tenant_id)

    async def create(config):
        if fail_provider:
            raise RuntimeError("synthetic provider diagnostic")
        gateway = BrowserMediaGateway()
        await gateway.initialize({"sample_rate": 16000, "input_sample_rate": 16000})
        session = SimpleNamespace(
            call_id=str(uuid4()), talklee_call_id=generate_talklee_call_id(), media_gateway=gateway,
            transcript_service=TranscriptService(), call_session=SimpleNamespace(conversation_history=[]),
            config=config,
        )
        created.append(session)
        return session

    async def example_turn(session):
        gateway, cid = session.media_gateway, session.call_id
        chunk = await asyncio.wait_for(gateway.get_audio_queue(cid).get(), 4)
        assert chunk == incoming
        for role, text in (("user", "When do you open?"), ("assistant", "Our opening day is Tuesday.")):
            session.transcript_service.accumulate_turn(
                cid, role, text, is_final=True, talklee_call_id=session.talklee_call_id)
        await gateway.send_audio(cid, outgoing)
        await gateway.flush_audio_buffer(cid)

    async def start(session, ws):
        await session.media_gateway.on_call_started(session.call_id, {"websocket": ws})
        session.turn = asyncio.create_task(example_turn(session))

    async def end(session):
        if hasattr(session, "turn"):
            await session.turn
        await session.media_gateway.cleanup()
        ended.append(session.call_id)

    async def connect(browser, *, disconnect=False):
        path = "/api/v1/ws/campaign-test/" + str(key)
        headers = browser.build_request("GET", path).headers.raw
        scope = {
            "type": "websocket", "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1", "scheme": "wss", "path": path, "raw_path": path.encode(),
            "query_string": b"first_speaker=user&allow_barge_in=true", "root_path": "",
            "headers": [(name.lower(), value) for name, value in headers],
            "client": ("192.0.2.202", 52804), "server": (urlsplit(API).hostname, 443), "subprotocols": [],
        }
        queue = asyncio.Queue()
        queue.put_nowait({"type": "websocket.connect"})
        events, audio = [], bytearray()

        async def send(event):
            if event["type"] == "websocket.send" and event.get("bytes") is not None:
                audio.extend(event["bytes"])
                if len(audio) >= len(outgoing):
                    queue.put_nowait({"type": "websocket.disconnect", "code": 1001} if disconnect else {
                        "type": "websocket.receive", "text": json.dumps({"type": "end_call"})})
            elif event["type"] == "websocket.send":
                message = json.loads(event["text"])
                events.append(message)
                if message["type"] == "ready":
                    queue.put_nowait({"type": "websocket.receive", "bytes": incoming})
            else:
                events.append(event)

        async with asyncio.timeout(10):
            await shop.app(scope, queue.get, send)
        return events, audio

    with pytest.MonkeyPatch.context() as local:
        local.setattr(get_tenant_ai_config_resolver(), "_db_lookup", lookup)
        local.setattr(get_voice_tuning_resolver(), "_db_lookup", tuning)
        local.setattr(get_container(), "_voice_orchestrator", SimpleNamespace(
            create_voice_session=create, start_pipeline=start, end_session=end))
        local.setattr(call_transcript_persister, "_schedule_call_summary",
                      lambda source, tenant, cid: summaries.append((tenant, cid)))
        refused, audio = await connect(other)
        assert refused[-1].get("code") == 1008 and not audio and not created
        failed, audio = await connect(client)
        assert failed[-1].get("code") == 1011 and not audio and not created
        assert "synthetic provider diagnostic" not in json.dumps(failed)
        assert any(e.get("reference") and "try again" in e["message"].lower() for e in failed)
        fail_provider = False
        for disconnect in (True, False):
            events, audio = await connect(client, disconnect=disconnect)
            ready = next((e for e in events if e["type"] == "ready"), None)
            assert ready and ready["campaign_id"] == str(key) and ready["first_speaker"] == "user"
            assert audio == outgoing and not any(e["type"] == "error" for e in events)
            session, cid = created[-1], ready["call_id"]
            assert session.call_id == cid and ended[-1] == cid and not session.media_gateway.is_session_active(cid)
            assert summaries[-1] == (str(account.tenant), cid)
            assert session.call_session._lead_capture_is_test
            route = "/api/v1/calls/" + cid + "/transcript"
            transcript = await client.get(route)
            assert transcript.status_code == 200 and transcript.json()["transcript_save_state"] == "complete"
            assert [t["content"] for t in transcript.json()["turns"]] == [
                "When do you open?", "Our opening day is Tuesday."]
            assert (await other.get(route)).status_code == 404
            row = await shop.conn.fetchrow(
                """SELECT c.status,c.is_test,c.duration_seconds,t.full_text FROM calls c
                   JOIN transcripts t ON t.call_id=c.id AND t.tenant_id=c.tenant_id
                   WHERE c.id=$1 AND c.tenant_id=$2 AND c.campaign_id=$3""", cid, account.tenant, key)
            assert row["status"] == "completed" and row["is_test"] and row["duration_seconds"] is not None
            assert "Tuesday" in row["full_text"]
    assert len(ended) == len(set(ended)) == len(summaries) == 2
    assert (await client.get(BASE)).json()["usage"]["remaining_minutes"] == 10
    assert not await shop.conn.fetchval("SELECT 1 FROM calls WHERE NOT is_test")


async def _workflows(client, other, call_path):
    route = call_path + "/workflow"
    assert (await client.get(route)).json() == {"workflow": None}
    for kind in ("warm", "hot", "follow_up"):
        change = {"leadType": kind, "notes": f"Class attendance update ({kind})",
                  "form": {"contact": "Robin Miles", "interest": "Tuesday afternoon",
                           "nextStep": "Confirm attendance", "completed": kind == "follow_up"}}
        saved = await client.put(route, json=change)
        assert saved.status_code == 200
        denied = await other.put(route, json={**change, "notes": "Wrong workspace"})
        assert denied.status_code == 404
        blocked = await other.get(route)
        assert blocked.status_code == 404 and "Robin" not in blocked.text
        fresh = (await client.get(route)).json()["workflow"]
        assert all(fresh[name] == value for name, value in change.items())


async def _captured_contacts(client, other, call_path):
    """Follow an edited contact through detail, filtered history, correction and withdrawal."""
    details = call_path + "/lead-details"
    address = "robin.workshop@example.com"
    number = "+12025550184"
    for kind, value, bad in (("email", address, "missing domain"), ("phone", number, "123")):
        url = details + "/" + kind
        payload = {"field_type": kind, "confirmed": True, "value": value}
        assert (await client.put(url, json={**payload, "value": bad})).status_code == 422
        assert (await client.put(url, json={**payload, "confirmed": False})).status_code == 422
        assert (await client.put(url, json=payload)).status_code == 200
        foreign = await other.put(url, json={**payload, "value": None})
        assert foreign.status_code in {404, 409} and value not in foreign.text
    denied = await other.get(details)
    assert denied.status_code in {200, 404} and address not in denied.text and number not in denied.text
    if denied.status_code == 200:
        assert denied.json()["details"] == []
    history = "/api/v1/calls/"
    for search in (address, "5550184"):
        owned = await client.get(history, params={"search": search})
        outside = await other.get(history, params={"search": search})
        assert owned.status_code == outside.status_code == 200
        assert outside.json()["items"] == [] and address not in outside.text
        row, = owned.json()["items"]
        for record in (row, (await client.get(call_path)).json()):
            assert record["id"] == call_path.rsplit("/", 1)[1]
            assert record["captured_email"] == address and record["captured_email_confirmed"] is True
            assert record["captured_phone"] == number and record["captured_phone_confirmed"] is True
    correction = {"field_type": "email", "value": "robin.changed@example.com", "confirmed": True}
    assert (await client.put(details + "/email", json=correction)).status_code == 200
    assert (await client.get(history, params={"search": address})).json()["items"] == []
    assert (await client.get(call_path)).json()["captured_email"] == correction["value"]
    assert (await client.put(details + "/email", json={**correction, "value": None})).status_code == 200
    assert (await client.get(history, params={"search": correction["value"]})).json()["items"] == []
    fresh = (await client.get(call_path)).json()
    assert fresh["captured_email"] is None and fresh["captured_email_confirmed"] is None
    assert fresh["captured_phone"] == number


async def _media(shop, client, other, account, call_id):
    sample = shop.media / "local-only.wav"
    with wave.open(str(sample), "wb") as media:
        media.setparams((1, 2, 8000, 80, "NONE", "uncompressed"))
        media.writeframes(bytes(160))
    expected = sample.read_bytes()
    recording = await shop.conn.fetchval(
        """INSERT INTO recordings_s3(tenant_id,call_id,s3_key,s3_bucket,file_size_bytes)
           VALUES ($1,$2,$3,'local',$4) RETURNING id""", account.tenant, call_id, str(sample), len(expected))
    base = "/api/v1/recordings/" + str(recording)
    part = await client.get(base + "/stream", headers={"Range": "bytes=0-15"})
    assert part.status_code == 206 and part.content == expected[:16]
    full = await client.get(base + "/download")
    assert full.status_code == 200 and full.content == expected
    assert "attachment" in full.headers["content-disposition"]
    for suffix in ("/download", "/stream", "/url"):
        denied = await other.get(base + suffix)
        assert denied.status_code == 404 and expected not in denied.content

    async def remove(http, key):
        return await http.request("DELETE", base, headers={"Idempotency-Key": key},
                                  json={"reason": "Erase the local silent recording after the buyer test"})

    assert (await client.delete(base)).status_code == 422
    assert (await remove(other, str(uuid4()))).status_code in {204, 404}
    assert sample.read_bytes() == expected
    assert (await client.get(base + "/download")).status_code == 200
    await shop.conn.execute(
        """INSERT INTO tenant_recording_policy(tenant_id,retention_days) VALUES($1,30)
           ON CONFLICT (tenant_id) DO UPDATE SET retention_days=30""", account.tenant)
    await shop.conn.execute(
        """UPDATE recordings_s3 SET created_at=now()-interval '31 days' WHERE tenant_id=$1 AND id=$2""",
        account.tenant, recording)
    for suffix in ("/stream", "/download"):
        expired = await client.get(base + suffix)
        assert expired.status_code == 410 and expected not in expired.content
    deletion_key = str(uuid4())
    assert (await remove(client, deletion_key)).status_code == 204
    assert not sample.exists()
    assert (await client.get(base + "/download")).status_code == 404
    assert (await remove(client, deletion_key)).status_code == 204


async def _campaign_contacts(shop, client, other, account, key):
    from app.domain.services.contact_permission import CONTACT_PERMISSION_STATEMENT_VERSION

    route = f"/api/v1/contacts/campaigns/{key}/upload?default_country=US"
    data = {
        "permission_basis": "express_consent",
        "permission_source": "Local test with synthetic contacts only",
        "permission_date": "2026-03-14",
        "permission_statement_version": CONTACT_PERMISSION_STATEMENT_VERSION,
    }
    fixture = (b"phone_number,first_name,last_name,email\n"
               b"+12025550157,Robin,Miles,robin@example.com\n"
               b"+12025550157,Duplicate,Record,other@example.com\n")
    invalid = fixture + b"invalid,Skipped,Row,invalid@example.com\n"
    files = {"file": ("buyer.csv", invalid, "text/csv")}
    unconfirmed = await client.post(route, files=files)
    assert unconfirmed.status_code == 422 and "contact_permission_required" in unconfirmed.text
    assert (await other.post(route, data=data, files=files)).status_code == 404
    invalid_result = await client.post(route, data=data, files=files)
    assert invalid_result.status_code == 422 and "phone_number" in invalid_result.text
    assert await shop.conn.fetchval("SELECT count(*) FROM leads WHERE campaign_id=$1", key) == 0
    files = {"file": ("buyer.csv", fixture, "text/csv")}
    upload = await client.post(route, data=data, files=files)
    assert upload.status_code == 200
    result = upload.json()
    assert result["total_rows"] == 2 and result["imported"] == 1
    assert result["duplicates_skipped"] == 1 and result["failed"] == 0
    replay = await client.post(route, data=data, files=files)
    assert replay.status_code == 200 and replay.json()["imported"] == 0
    leads = await shop.conn.fetch("SELECT id,tenant_id,phone_number FROM leads WHERE campaign_id=$1", key)
    assert len(leads) == 1 and leads[0]["tenant_id"] == account.tenant
    assert leads[0]["phone_number"] == "+12025550157"
    records = f"/api/v1/campaigns/{key}/contacts"
    assert "5550157" in (await client.get(records)).text
    denied = await other.get(records)
    assert denied.status_code == 404 and "5550157" not in denied.text
    return leads[0]["id"]


async def _campaign_controls(shop, client, other, account, key):
    from unittest.mock import AsyncMock
    from app.api.v1.endpoints import telephony_bridge
    from app.domain.services.campaign_service import CampaignService

    root = f"/api/v1/campaigns/{key}"
    no_calls = AsyncMock(return_value={"status": "confirmed", "total_selected": 0, "confirmed": 0, "deferred": 0})
    with pytest.MonkeyPatch.context() as devices:
        devices.setattr(telephony_bridge, "hangup_calls_for_campaign", no_calls)
        # No bridge is running. Only the readiness probe is simulated on the
        # positive path. A local queue receives jobs without a consumer.
        ready = AsyncMock(return_value={"ready": False, "reason_code": "telephony_unavailable",
                                         "reason": "Test line disconnected"})
        devices.setattr(CampaignService, "_evaluate_outbound_readiness", ready)
        denied = await client.post(root + "/start")
        assert denied.status_code == 409 and "campaign_not_ready" in denied.text
        assert await shop.conn.fetchval("SELECT count(*) FROM dialer_jobs WHERE campaign_id=$1", key) == 0
        ready.return_value = {"ready": True}
        for action, status in (("start", "running"), ("pause", "paused"), ("start", "running"), ("stop", "stopped")):
            rejected = await other.post(f"{root}/{action}")
            assert rejected.status_code == 404
            operated = await client.post(f"{root}/{action}")
            assert operated.status_code == 200, action
            view = await client.get(root)
            assert view.json()["campaign"]["status"] == status
            jobs = await shop.conn.fetch(
                "SELECT tenant_id, status FROM dialer_jobs WHERE campaign_id=$1", key)
            assert len(jobs) == 1 and jobs[0]["tenant_id"] == account.tenant
            if status == "stopped":
                assert jobs[0]["status"] in {"cancelled", "canceled"}
            else:
                assert jobs[0]["status"] in {"pending", "queued", "dispatched", "dispatching"}
        assert no_calls.await_count == 2
        assert all(str(c.kwargs["tenant_id"]) == str(account.tenant) for c in no_calls.await_args_list)
        assert await shop.conn.fetchval("SELECT count(*) FROM calls WHERE campaign_id=$1", key) == 0
