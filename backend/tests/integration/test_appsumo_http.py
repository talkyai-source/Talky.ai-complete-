"""Offline lifecycle through HTTP and a migrated PostgreSQL database.

The external AppSumo transport, invite cache, signed-in principal and pool lease are fixtures.
Real signatures, redirects, browser cookies, database policies and meter reads are exercised.
"""
from contextlib import asynccontextmanager
from ipaddress import IPv4Address
import json
import secrets
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric import rsa
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI, Request
from pydantic import SecretStr

from app.api.v1.dependencies import CurrentUser
from app.api.v1.endpoints import appsumo as routes
from app.core.config import Settings
from app.core.error_handlers import register_error_handlers
from app.core.security.csrf import CSRFMiddleware
from app.domain.services.appsumo import oidc
from app.domain.services.appsumo.licenses import fingerprint
from tests.integration.test_appsumo_pg import workspace_fixture as workspace_fixture
from tests.unit.test_appsumo_oidc import _identity, _jwk
from tests.unit.test_appsumo_webhook import _sign

pytestmark = pytest.mark.integration
FRONTEND = "https://app.example.invalid"
API = "https://api.example.invalid"
BASE = "/api/v1/billing/appsumo"
START = "/api/v1/auth/appsumo/redeem"
HEADERS = {"Origin": FRONTEND}


@pytest_asyncio.fixture
async def shop(deal, monkeypatch):
    pool = object()
    db = deal.conn
    app = FastAPI()
    app.add_middleware(CSRFMiddleware, allowed_origins=[FRONTEND])
    register_error_handlers(app)
    app.include_router(routes.router, prefix="/api/v1")
    signing_material = secrets.token_urlsafe(32)
    settings = Settings(
        _env_file=None, appsumo_enabled=True, appsumo_intake_enabled=True, appsumo_product_id=39, frontend_url=FRONTEND,
        api_base_url=API, appsumo_private_key=SecretStr(signing_material), appsumo_client_id="example",
        appsumo_client_secret=SecretStr(secrets.token_urlsafe(32)),
    )
    session = await db.fetchval(
        """INSERT INTO security_sessions(user_id,session_token_hash,expires_at)
           VALUES($1,$2,now()+interval '2 hours') RETURNING id""", deal.admin, secrets.token_hex(32))
    state = SimpleNamespace(
        tenant=deal.a, admin=deal.admin, sid=session, license_key=str(uuid4()), signing_material=signing_material, conn=db,
        current=CurrentUser(str(deal.admin), "admin@example.invalid", str(deal.a), "tenant_admin"),
        settings=settings, nonce=None, contacts=[], second_tenant=deal.b, other=deal.other,
    )

    async def authenticated(request: Request):
        request.state.authenticated_session_id = str(state.sid)
        return state.current

    @asynccontextmanager
    async def lease(source, tenant, **opts):
        assert tenant is None and source is pool
        async with db.transaction():
            yield db

    app.dependency_overrides[routes.get_settings] = lambda: settings
    app.dependency_overrides[routes.get_db_pool] = lambda: pool
    app.dependency_overrides[routes.read_billing] = authenticated
    app.dependency_overrides[routes.change_billing] = authenticated
    monkeypatch.setattr(routes, "acquire_with_tenant", lease)
    state.invite_cache = FakeRedis(decode_responses=True)
    monkeypatch.setattr(routes, "get_container", lambda: SimpleNamespace(redis=state.invite_cache))
    signer = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    exchange = oidc.exchange
    state.signer = signer
    state.proof_time = None
    state.key_reads = 0

    async def local_public_keys():
        state.key_reads += 1
        return {"keys": [_jwk(signer)]}

    monkeypatch.setattr(oidc, "_download_logout_keys", local_public_keys)
    monkeypatch.setattr(oidc, "logout_keys", oidc.LogoutKeys())

    def provider(request):
        state.contacts.append(request.url.path)
        if str(request.url) == oidc.ISSUER + "/jwks":
            return httpx.Response(200, json={"keys": [_jwk(signer)]})
        assert str(request.url) == oidc.ISSUER + "/token"
        times = {"iat": state.proof_time, "exp": state.proof_time + 300} if state.proof_time else {}
        return httpx.Response(200, json={
            "id_token": _identity(signer, state.nonce, changes=times), "scope": "openid email profile appsumo:licenses",
            "appsumo_redemption": {"product_id": 39, "license_key": state.license_key, "status": "active", "tier": 1},
        })

    async def offline(*args):
        return await exchange(*args, transport=httpx.MockTransport(provider))

    monkeypatch.setattr(oidc, "exchange", offline)

    @app.post("/synthetic/campaign")
    async def exceed():
        async with db.transaction():
            await db.execute("INSERT INTO campaigns(tenant_id,name,status) VALUES ($1,'Test','running')", state.tenant)
        return {"ok": True}

    # Request limits count per address, so tests in one process must not share one.
    addr = (str(IPv4Address((10 << 24) + state.admin.int % (1 << 24))), 8000)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app, client=addr), base_url=API) as http:
        state.http = http
        yield state
    await state.invite_cache.aclose()


async def _event(shop, kind, ms, tier=1, previous=None):
    body = {
        "event": kind, "license_key": shop.license_key, "tier": tier, "partner_plan_name": f"Sample {tier}",
        "created_at": 1767225600000 + ms, "event_timestamp": 1767225601000 + ms,
        "license_status": "inactive" if kind == "activate" else "active",
    }
    if previous:
        body["prev_license_key"] = previous
    raw = json.dumps(body, indent=2).encode()
    response = await shop.http.post(BASE + "/webhooks", content=raw, headers=_sign(raw, shop.signing_material))
    assert response.status_code == 200 and response.json() == {"success": True, "event": kind}


async def _start(shop):
    response = await shop.http.get(START, params={"iss": oidc.ISSUER, "appsumo_redemption": secrets.token_urlsafe(32)})
    assert response.status_code == 303 and response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["location"].startswith(oidc.ISSUER + "/authorize?")
    params = parse_qs(urlsplit(response.headers["location"]).query)
    shop.nonce = params["nonce"][0]
    assert oidc.SESSION in shop.http.cookies
    cookie = shop.http.cookies[oidc.SESSION]
    assert await shop.conn.fetchval("SELECT count(*) FROM appsumo_oauth_states WHERE browser_digest=$1",
                                    fingerprint(cookie)) == 1
    return {"iss": oidc.ISSUER, "state": params["state"][0], "code": secrets.token_urlsafe(32)}


async def _prepare(shop):
    await _event(shop, "purchase", 1)
    await _event(shop, "activate", 2)
    await _event(shop, "activate", 2)
    callback = await _start(shop)
    response = await shop.http.get(oidc.CALLBACK, params=callback)
    assert response.status_code == 303 and response.headers["location"] == FRONTEND + "/appsumo?result=confirm"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert "no-store" in response.headers["cache-control"]
    assert callback["code"] not in response.headers["location"]
    assert oidc.CLAIM in shop.http.cookies and oidc.SESSION not in shop.http.cookies
    cookie = next(h for h in response.headers.get_list("set-cookie") if h.startswith(oidc.CLAIM))
    assert all(word in cookie for word in ("Secure", "HttpOnly", "SameSite=lax", "Max-Age=900", "Path=/"))
    assert "Domain=" not in cookie
    assert shop.contacts == ["/oauth2/token", "/oauth2/jwks"]
    return callback


async def _details(shop):
    response = await shop.http.get(BASE)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    assert shop.license_key not in response.text
    return response.json()


def _body(shop):
    return {"tenant_id": str(shop.tenant), "version": "sample-1"}


@pytest.mark.asyncio
async def test_preview_bind_limits_upgrade_refund_and_resume(shop):
    await _prepare(shop)
    view = await _details(shop)
    assert view["status"] == "none" and view["owner"] and view["recent_sign_in"]
    assert view["pending"]["tier"] == 1 and view["pending"]["minutes"] == 10
    assert shop.http.cookies[oidc.CLAIM] not in str(view)
    response = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
    assert response.status_code == 200 and response.json() == {"result": "bound"}, response.text
    assert oidc.CLAIM not in shop.http.cookies
    view = await _details(shop)
    assert view["status"] == "active" and view["pending"] is None
    assert view["usage"]["remaining_minutes"] == 10 and view["window_start"] < view["renews_at"]
    assert view["current"]["concurrent_calls"] == 1
    assert (await shop.http.post("/synthetic/campaign", headers=HEADERS)).status_code == 200
    exceeded = await shop.http.post("/synthetic/campaign", headers=HEADERS)
    assert exceeded.status_code == 409 and exceeded.json()["error"]["code"] == "deal_agents"
    assert "INSERT" not in exceeded.text and exceeded.headers["cache-control"] == "no-store"
    old = shop.license_key
    shop.license_key = str(uuid4())
    await _event(shop, "upgrade", 3, tier=2, previous=old)
    above = await _details(shop)
    assert above["current"]["tier"] == 2 and above["renews_at"] == view["renews_at"]
    await shop.conn.execute("INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',3)",
                            shop.tenant)
    await _event(shop, "deactivate", 4, tier=2)
    after = await _details(shop)
    assert after["status"] == "paused" and after["usage"]["purchased_minutes_left"] == 3
    assert after["usage"]["included_minutes_left"] == 0
    resume = await shop.http.post(BASE + "/resume", headers=HEADERS, json={"tenant_id": str(shop.tenant)})
    assert resume.json() == {"result": "resumed"}
    assert (await _details(shop))["status"] == "none"


@pytest.mark.asyncio
async def test_cancel_wrong_issuer_replayed_and_expired_state(shop):
    params = await _start(shop)
    params.pop("code")
    params["error"] = "access_denied"
    for bad in ({"iss": "https://example.invalid"}, {"state": "x" * 43}):
        failed = await shop.http.get(oidc.CALLBACK, params={**params, **bad})
        assert failed.headers["location"].endswith("?result=invalid")
    saved = shop.http.cookies[oidc.SESSION]
    denied = await shop.http.get(oidc.CALLBACK, params=params)
    assert denied.headers["location"].endswith("?result=cancelled")
    assert oidc.CLAIM not in shop.http.cookies
    replay = await shop.http.get(oidc.CALLBACK, params=params, headers={"Cookie": oidc.SESSION + "=" + saved})
    assert replay.headers["location"].endswith("?result=invalid")
    fresh = await _start(shop)
    await shop.conn.execute(
        """UPDATE appsumo_oauth_states SET created_at=now()-interval '15 minutes',expires_at=now()-interval '5 minutes'
           WHERE state_digest=$1""", fingerprint(fresh["state"]))
    expired = await shop.http.get(oidc.CALLBACK, params=fresh)
    assert expired.headers["location"].endswith("?result=invalid")
    assert not shop.contacts


@pytest.mark.asyncio
async def test_cannot_claim_with_unverifiable_invites_and_can_retry_same_ticket(shop, monkeypatch):
    await _prepare(shop)
    with monkeypatch.context() as local:
        local.setattr(routes, "get_container", lambda: SimpleNamespace(redis=None))
        response = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
        assert response.status_code == 503 and response.headers["cache-control"] == "no-store"
        assert "license_unavailable" in response.text and "redis" not in response.text.lower()
    assert oidc.CLAIM in shop.http.cookies
    assert (await _details(shop))["status"] == "none"
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_licenses WHERE tenant_id IS NOT NULL")
    retried = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
    assert retried.status_code == 200 and retried.json() == {"result": "bound"}


@pytest.mark.asyncio
async def test_claim_requires_csrf_role_matching_workspace_recent_session_and_exact_version(shop):
    await _prepare(shop)
    name, body = BASE + "/claim", _body(shop)
    assert (await shop.http.post(name, json=body)).status_code == 403
    assert (await shop.http.post(name, headers=HEADERS, json={**body, "user_id": str(shop.other)})).status_code == 422
    shop.current.role = "user"
    assert (await _details(shop))["pending"] is None
    assert (await shop.http.post(name, headers=HEADERS, json=body)).status_code == 403
    shop.current.role = "tenant_admin"
    for changes, expected in (({"tenant_id": str(shop.second_tenant)}, "workspace_changed"),
                              ({"version": "sample-2"}, "terms_changed")):
        response = await shop.http.post(name, headers=HEADERS, json={**body, **changes})
        assert response.json()["error"]["code"] == expected, response.text
    await shop.conn.execute(
        "UPDATE security_sessions SET created_at=now()-interval '20 minutes' WHERE id=$1", shop.sid)
    assert not (await _details(shop))["recent_sign_in"]
    refused = await shop.http.post(name, headers=HEADERS, json=body)
    assert refused.json()["error"]["code"] == "recent_login_required"
    assert oidc.CLAIM in shop.http.cookies
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_licenses WHERE tenant_id IS NOT NULL")


@pytest.mark.asyncio
async def test_no_claim_before_partner_activation_or_while_disabled(shop):
    params = await _start(shop)
    response = await shop.http.get(oidc.CALLBACK, params=params)
    assert response.headers["location"].endswith("?result=pending")
    assert oidc.CLAIM not in shop.http.cookies
    shop.settings.appsumo_enabled = False
    assert (await shop.http.get(START)).status_code == 404
    assert (await shop.http.get(oidc.CALLBACK, params=params)).status_code == 404
    assert (await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))).status_code == 404
    assert (await _details(shop)) == {"enabled": False}


@pytest.mark.asyncio
async def test_a_buyer_who_returns_before_the_partner_message_still_gets_exactly_one_plan(shop):
    async def come_back():
        response = await shop.http.get(oidc.CALLBACK, params=await _start(shop))
        return response.headers["location"].rsplit("=", 1)[1]

    async def held():
        return tuple(await shop.conn.fetchrow(
            "SELECT count(*), count(*) FILTER (WHERE tenant_id=$1 AND state='active') FROM appsumo_licenses", shop.tenant))

    before = (await held())[0]
    # Sign-in first: nothing to confirm yet, and nothing is given.
    assert await come_back() == "pending"
    assert oidc.CLAIM not in shop.http.cookies and (await held()) == (before, 0)
    # The messages arrive, each of them twice.
    for kind, moment in (("purchase", 1), ("purchase", 1), ("activate", 2), ("activate", 2)):
        await _event(shop, kind, moment)
    assert (await held()) == (before + 1, 0), "a message alone never picks a workspace"
    assert await come_back() == "confirm"
    first = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
    assert first.status_code == 200 and first.json() == {"result": "bound"}
    # Every later try finds the same plan: another message, another sign-in, another confirmation.
    await _event(shop, "activate", 2)
    assert await come_back() == "confirm"
    again = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
    assert again.status_code == 200 and again.json() == {"result": "unchanged"}
    assert (await held()) == (before + 1, 1)
    view = await _details(shop)
    assert view["status"] == "active" and view["usage"]["remaining_minutes"] == 10


SIGNOUT = "/api/v1/auth/appsumo/logout"


async def _send_logout(shop, *, expected=200, signed=None, **changes):
    from tests.unit.test_appsumo_oidc import _signout

    content = signed or _signout(shop.signer, changes=changes)
    response = await shop.http.post(SIGNOUT, data={"logout_token": content})
    assert response.status_code == expected
    assert "no-store" in response.headers.get("cache-control", "")
    assert "location" not in response.headers and "set-cookie" not in response.headers
    assert content not in response.text
    return content


@pytest.mark.asyncio
async def test_partner_logout_withdraws_every_pending_confirmation_but_leaves_local_login(shop):
    await _prepare(shop)
    first = shop.http.cookies[oidc.CLAIM]
    repeat = await shop.http.get(oidc.CALLBACK, params=await _start(shop))
    assert repeat.status_code == 303 and "?result=confirm" in repeat.headers["location"]
    assert first != shop.http.cookies[oidc.CLAIM]
    assert (await _details(shop))["pending"]["tier"] == 1
    await _send_logout(shop, sub="differentbuyer")
    assert (await _details(shop))["pending"]["tier"] == 1
    signed = await _send_logout(shop)
    await _send_logout(shop, signed=signed, expected=400)
    for ticket in (shop.http.cookies[oidc.CLAIM], first):
        shop.http.cookies.set(oidc.CLAIM, ticket, domain="api.example.invalid", path="/")
        view = await _details(shop)
        assert view["pending"] is None and view["pending_problem"] == "invalid_ticket"
        denied = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
        assert denied.status_code == 409 and denied.json()["error"]["code"] == "invalid_ticket"
    assert not await shop.conn.fetchval("SELECT 1 FROM appsumo_licenses WHERE tenant_id IS NOT NULL")
    assert not await shop.conn.fetchval("SELECT revoked FROM security_sessions WHERE id=$1", shop.sid)


@pytest.mark.asyncio
async def test_logout_before_callback_includes_equal_second_and_no_late_event_can_restore_a_claim(shop):
    import time

    reference = int(time.time()) - 30
    await _send_logout(shop, iat=reference, exp=reference + 120)
    await _send_logout(shop, iat=reference - 15, exp=reference + 105)
    await _event(shop, "purchase", 1)
    await _event(shop, "activate", 2)
    for issued in (reference - 1, reference):
        shop.proof_time = issued
        callback = await shop.http.get(oidc.CALLBACK, params=await _start(shop))
        assert callback.status_code == 303 and "?result=invalid" in callback.headers["location"]
        assert oidc.CLAIM not in shop.http.cookies
    shop.proof_time = reference + 1
    fresh = await shop.http.get(oidc.CALLBACK, params=await _start(shop))
    assert "?result=confirm" in fresh.headers["location"]
    result = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
    assert result.status_code == 200 and result.json() == {"result": "bound"}
    await _send_logout(shop)
    view = await _details(shop)
    assert view["status"] == "active" and view["usage"]["remaining_minutes"] == 10 and view["recent_sign_in"]


@pytest.mark.asyncio
async def test_logout_form_is_bounded_and_only_post_verification_failures_consume_the_failure_allowance(shop):
    from tests.unit.test_appsumo_oidc import _signout

    http = shop.http
    signed = _signout(shop.signer)
    invalid = _signout(shop.signer, changes={"aud": "wrong"})
    wrong_type = _identity(shop.signer, "example")
    for content in ("", "other=missing", "logout_token=" + "a" * 17000, "logout_token=" + wrong_type,
                    f"logout_token={signed}&logout_token={signed}", "logout_token=not.a.token"):
        response = await http.post(SIGNOUT, content=content,
                                   headers={"Content-Type": "application/x-www-form-urlencoded"})
        assert response.status_code == 400
    assert (await http.post(SIGNOUT, json={"logout_token": signed})).status_code == 400
    assert not shop.key_reads and await shop.invite_cache.dbsize() == 0
    assert not await shop.conn.fetchval("SELECT 1 FROM appsumo_signouts")
    for _ in range(10):
        await _send_logout(shop, expected=400, signed=invalid)
    await _send_logout(shop, expected=429, signed=invalid)
    assert not await shop.conn.fetchval("SELECT 1 FROM appsumo_signouts")
    assert shop.key_reads == 1
    await _send_logout(shop, signed=signed)
    assert await shop.conn.fetchval("SELECT count(*) FROM appsumo_signouts") == 1
    assert await shop.conn.fetchval("SELECT count(*) FROM appsumo_logout_receipts") == 1
    shop.settings.appsumo_enabled = False
    assert (await http.post(SIGNOUT, data={"logout_token": signed})).status_code == 404
