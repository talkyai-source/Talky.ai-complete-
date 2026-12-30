"""Every documented read answers on a real database, and staff writes round-trip.

Run alone on a new empty database, like the buyer rehearsal it borrows. One
workspace has data, a second must never see it, and a staff member signs in
with a second factor. Nothing leaves the machine.
"""
import base64
import hashlib
import re
from uuid import uuid4

import pyotp
import pytest

from app.domain.services.appsumo import codes
from tests.integration.test_appsumo_buyer import _browser, _post, _signup, buyers as buyers

pytestmark = pytest.mark.integration

# These need a provider key, a metrics token or running workers.
NOT_CONFIGURED_HERE = {"/api/v1/ask-ai/greeting", "/api/v1/healthz/workers", "/metrics"}
# A workspace administrator may read these for the own workspace only.
OWN_WORKSPACE = {"/api/v1/admin/actions", "/api/v1/admin/actions/{action_id}"}


async def _paying(shop, http, account):
    raw = codes.generate(39, "sample-1", 1)
    async with shop.conn.transaction():
        await shop.conn.execute("SET LOCAL app.bypass_rls='on'")
        await codes.load_batch(shop.conn, codes.parse_csv(raw))
    await _post(http, "billing/appsumo/code", {
        "tenant_id": str(account.tenant), "redemption_code": raw.decode().strip().split(",")[-1]})
    await _post(http, "billing/appsumo/claim", {"tenant_id": str(account.tenant), "version": "sample-1"})


async def _staff(shop, http):
    from app.core.security.totp import encrypt_totp_secret

    account, secret = await _signup(shop, http, "Service team"), pyotp.random_base32()
    await shop.conn.execute("UPDATE user_profiles SET role='platform_admin',mfa_enabled=TRUE WHERE id=$1", account.user)
    await shop.conn.execute(
        "INSERT INTO user_mfa(user_id,totp_secret_enc,enabled,verified_at) VALUES($1,$2,TRUE,NOW())",
        account.user, encrypt_totp_secret(secret))
    http.cookies.clear()
    challenge = (await _post(http, "auth/login", {"email": account.email, "password": account.phrase})).json()
    verified = await _post(http, "auth/mfa/verify", {
        "challenge_token": challenge["mfa_challenge_token"], "code": pyotp.TOTP(secret).now()})
    http.headers["Authorization"] = "Bearer " + verified.json()["access_token"]
    return account


async def _campaign(shop, http, account):
    from app.api.v1.endpoints.ai_options import _english_google_voices

    campaign = (await _post(http, "campaigns/", {
        "name": "Visible only here", "persona_type": "customer_support", "agent_names": ["Sam"],
        "company_name": "Example Store", "knowledge_driven": True, "tts_provider": "google",
        "voice_id": _english_google_voices()[0].id, "pipeline_mode": "cascaded",
        "system_prompt": "Ask what the caller needs."})).json()["campaign"]["id"]
    lead = await shop.conn.fetchval(
        "INSERT INTO leads(tenant_id,campaign_id,phone_number,first_name) VALUES($1,$2,'+12025550157','Robin') RETURNING id",
        account.tenant, campaign)
    call = await shop.conn.fetchval(
        """INSERT INTO calls(tenant_id,campaign_id,lead_id,phone_number,status,started_at,ended_at,duration_seconds,transcript,outcome)
           VALUES($1,$2,$3,'+12025550157','completed',now()-interval '1 minute',now(),42,'Private words','answered') RETURNING id""",
        account.tenant, campaign, lead)
    return {"tenant_id": account.tenant, "user_id": account.user, "campaign_id": campaign,
            "call_id": call, "lead_id": lead, "contact_id": lead}


async def _reads(shop, owner, outsider, staff, ids):
    private = [str(value) for value in ids.values()] + ["5550157", "Private words", "Visible only here"]
    broken, leaked, open_to_customers, seen = [], [], [], 0
    for path, operations in shop.app.openapi()["paths"].items():
        if "get" not in operations or path in NOT_CONFIGURED_HERE:
            continue
        seen += 1
        address = re.sub(r"\{([^}:]+)(:[^}]+)?\}", lambda name: str(ids.get(name[1]) or uuid4()), path)
        for who, http in (("owner", owner), ("outsider", outsider), ("staff", staff)):
            answer = await http.get(address)
            if answer.status_code >= 500:
                broken.append((who, path, answer.status_code))
            if who == "outsider" and any(value in answer.text for value in private):
                # An identifier in the request may be repeated in a refusal, never in an answer.
                if answer.status_code < 400:
                    leaked.append(path)
            if who != "staff" and "/admin/" in path and path not in OWN_WORKSPACE and answer.status_code not in (403, 404):
                open_to_customers.append((path, answer.status_code))
    assert (broken, leaked, open_to_customers) == ([], [], [])
    assert seen > 200


async def _call(http, method, path, body=None, expected=200):
    answer = await http.request(method, "/api/v1/" + path, json=body)
    assert answer.status_code == expected, f"{method} {path}: {answer.status_code} {answer.text[:300]}"
    return answer.json() if answer.content else None


async def _staff_writes(staff, own, customer):
    for paused in (True, False):
        await _call(staff, "PUT", "admin/calls/pause", {"paused": paused})
        assert (await _call(staff, "GET", "admin/calls/pause-status"))["paused"] is paused

    kept = f"admin/secrets/tenants/{own.tenant}/secrets"
    for method, ending in (("POST", "/compromise?reason=Rehearsal"), ("DELETE", "?reason=Rehearsal")):
        made = await _call(staff, "POST", kept, {"secret_name": f"Example key {method}", "secret_type": "TENANT_API_KEY", "value": {}})
        key = {"api_key": made["api_key"]}
        one = f"{kept}/{made['secret_id']}"
        assert made["api_key"] not in str(await _call(staff, "GET", kept)) + str(await _call(staff, "GET", one))
        assert (await _call(staff, "POST", "admin/secrets/validate-api-key", key))["valid"] is True
        await _call(staff, method, one + ending)
        await _call(staff, "POST", "admin/secrets/validate-api-key", key, 401)
    # Staff with a workspace of their own still reach every customer's keys, as in the audit log.
    assert (await _call(staff, "GET", f"admin/secrets/tenants/{customer.tenant}/secrets"))["secrets"] == []

    asked = await _call(staff, "POST", "admin/emergency/request", {
        "scenario": "security_incident", "justification": "Rehearsal of the emergency steps", "requested_access": ["read"]})
    emergency = "admin/emergency/" + str(asked["request_id"])
    assert (await _call(staff, "GET", emergency))["status"] == "pending"
    await _call(staff, "POST", emergency + "/deny", {"reason": "Rehearsal only"})
    assert (await _call(staff, "GET", emergency))["status"] == "denied"
    await _call(staff, "POST", emergency + "/review", {"notes": "Reviewed after the rehearsal"})
    await _call(staff, "DELETE", emergency + "/session", expected=409)  # no session was ever started
    unknown = f"admin/emergency/{uuid4()}"
    await _call(staff, "POST", unknown + "/deny", {"reason": "Nothing here"}, 404)
    await _call(staff, "POST", unknown + "/review", {"notes": "Nothing here"}, 404)
    await _call(staff, "DELETE", unknown + "/session", expected=404)

    event = await _call(staff, "POST", "admin/security-events/events", {
        "event_type": "rehearsal", "severity": "HIGH", "title": "Example event", "description": "Synthetic"})
    assert str(event["event_id"]) in str(await _call(staff, "GET", "admin/security-events/alerts/open"))

    limits = f"admin/partners/{customer.tenant}/limits"
    await _call(staff, "PUT", limits, {"max_tenants": 5})
    assert (await _call(staff, "GET", limits))["max_tenants"] == 5
    await _call(staff, "PUT", f"admin/partners/{uuid4()}/limits", {"max_tenants": 5}, 404)


async def _numbers(owner, outsider):
    check = "dnc/check?e164=%2B14155550147"
    assert (await _call(owner, "GET", check))["on_dnc"] is False
    blocked = await _call(owner, "POST", "dnc/", {"e164": "+1 (415) 555-0147"}, 201)
    assert (await _call(owner, "GET", check))["on_dnc"] is True
    assert (await _call(outsider, "GET", check))["on_dnc"] is False
    await _call(outsider, "DELETE", f"dnc/{blocked['id']}", expected=204)  # says the same for an unknown entry
    assert (await _call(owner, "GET", check))["on_dnc"] is True, "Another workspace removed the entry"
    await _call(owner, "DELETE", f"dnc/{blocked['id']}", expected=204)
    assert (await _call(owner, "GET", check))["on_dnc"] is False

    line = await _call(owner, "POST", "tenant-phone-numbers/", {"e164": "+14155550148"}, 201)
    await _call(outsider, "DELETE", f"tenant-phone-numbers/{line['id']}", expected=404)
    await _call(owner, "DELETE", f"tenant-phone-numbers/{line['id']}", expected=204)
    kept = [row for row in await _call(owner, "GET", "tenant-phone-numbers/") if row["id"] == line["id"]]
    assert [row["status"] for row in kept] in ([], ["revoked"])


@pytest.mark.asyncio
async def test_every_read_and_the_staff_writes(buyers, monkeypatch):
    from app.core.config import get_settings

    monkeypatch.setenv("TOTP_ENCRYPTION_KEY", base64.urlsafe_b64encode(hashlib.sha256(b"synthetic").digest()).decode())
    monkeypatch.setattr(get_settings(), "appsumo_code_redemption_enabled", True)
    async with _browser(buyers, 231) as owner, _browser(buyers, 232) as outsider, _browser(buyers, 233) as team:
        first = await _signup(buyers, owner, "First workspace")
        await _signup(buyers, outsider, "Second workspace")
        await _paying(buyers, owner, first)
        ids = await _campaign(buyers, owner, first)
        service = await _staff(buyers, team)
        async with buyers.conn.transaction():
            await buyers.conn.execute("SET LOCAL app.bypass_rls='on'")
            await buyers.conn.execute("UPDATE tenants SET is_partner=TRUE WHERE id=$1", first.tenant)
        await _reads(buyers, owner, outsider, team, ids)
        await _staff_writes(team, service, first)
        await _numbers(owner, outsider)
        assert not buyers.contacts, "A partner was contacted"
