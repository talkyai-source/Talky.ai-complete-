"""HTTP behaviour: Salesforce callback and connection test, and the signed mark-spam webhook."""
from __future__ import annotations

import hashlib
import json
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from cryptography.fernet import Fernet

from app.api.v1.dependencies import get_db_client
from app.api.v1.endpoints import campaigns, salesforce, webhooks_secure
from app.core.security.webhook_verification import WebhookSecretManager, compute_signature_with_timestamp
from app.domain.services.call_service import CallService
from app.infrastructure.connectors import encryption
from app.infrastructure.connectors.crm import salesforce as salesforce_crm
from tests.unit.test_route_behaviour_b_fakes import (
    OTHER_WORKSPACE, WORKSPACE, FakePool, TableDB, account, build_app, call,
)

CAMPAIGN = "33333333-3333-4333-8333-333333333333"
PHONE = "+12025550123"


@pytest.fixture(autouse=True)
def _isolated_tenant_context(monkeypatch):
    from app.core.security.tenant_isolation import clear_tenant_context

    def unavailable():
        raise RuntimeError("Container not initialized")

    monkeypatch.setattr("app.core.container.get_db_pool_from_container", unavailable)
    clear_tenant_context()
    yield
    clear_tenant_context()


# ---- 25. POST /connectors/salesforce/callback-requests/{tenant}/{token} ----

@pytest.fixture
def token():
    return uuid4().hex


@pytest.fixture
def dialer(monkeypatch):
    started: list[dict] = []

    class Service:
        async def start_campaign(self, **kwargs):
            started.append(kwargs)
            return SimpleNamespace(jobs_enqueued=1)

    monkeypatch.setattr(campaigns, "_get_campaign_service", lambda _db: Service())
    return started


def _callback_db(token, *, campaign_owner=WORKSPACE, dnc=None, leads=()):
    return TableDB(
        pool=FakePool(("FROM dnc_entries", dnc)),
        connectors=[{"id": "conn-1", "tenant_id": WORKSPACE, "type": "crm", "provider": "salesforce",
                     "status": "active",
                     "config": {"webhook_token_hash": hashlib.sha256(token.encode()).hexdigest(),
                                "callback_campaign_id": CAMPAIGN}}],
        campaigns=[{"id": CAMPAIGN, "tenant_id": campaign_owner, "direction": "outbound",
                    "status": "running", "script_config": {}, "name": "Callbacks"}],
        leads=list(leads),
    )


async def _callback(db, token, tenant=WORKSPACE, headers=None, **payload):
    app = build_app(salesforce.router, overrides={get_db_client: lambda: db})
    return await call(app, "POST", f"/api/v1/connectors/salesforce/callback-requests/{tenant}/{token}",
                      json={"phone": PHONE, "record_id": "00Q000000000001", "first_name": "Sam", **payload},
                      headers=headers)


async def test_callback_saves_a_lead_for_that_workspace_and_queues_the_dial(token, dialer):
    db = _callback_db(token)
    response = await _callback(db, token)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["accepted"], body["queued"], body["jobs_enqueued"], body["duplicate"]) == (True, True, 1, False)
    [lead] = db.tables["leads"]
    assert lead["id"] == body["lead_id"]
    assert (lead["tenant_id"], lead["campaign_id"], lead["phone_number"]) == (WORKSPACE, CAMPAIGN, PHONE)
    assert lead["crm_contact_id"] == "00Q000000000001"
    [contact_list] = db.tables["contact_lists"]
    assert contact_list["tenant_id"] == WORKSPACE and contact_list["id"] == body["list_id"]
    assert contact_list["consent_basis"] == "made_an_enquiry"
    assert dialer == [{"campaign_id": CAMPAIGN, "tenant_id": WORKSPACE,
                       "list_id": body["list_id"], "allow_running": True}]
    [(_sql, args)] = db.pool.conn.statements("FROM dnc_entries")
    assert args == (WORKSPACE, PHONE)


async def test_a_repeated_callback_reuses_the_lead(token, dialer):
    db = _callback_db(token)
    first = (await _callback(db, token)).json()
    second = await _callback(db, token)
    assert second.status_code == 200, second.text
    assert second.json()["duplicate"] is True and second.json()["lead_id"] == first["lead_id"]
    assert len(db.tables["leads"]) == 1 and len(db.tables["contact_lists"]) == 1


@pytest.mark.parametrize("case", ["wrong_token", "other_workspace", "not_a_uuid"])
async def test_callback_refuses_bad_credentials_and_writes_nothing(token, dialer, case):
    db = _callback_db(token)
    tenant = {"other_workspace": OTHER_WORKSPACE, "not_a_uuid": "nope"}.get(case, WORKSPACE)
    response = await _callback(db, uuid4().hex if case == "wrong_token" else token, tenant=tenant)
    assert response.status_code == 401, response.text
    assert db.writes() == [] and dialer == []


async def test_callback_header_token_takes_the_place_of_the_path_token(token, dialer):
    accepted = await _callback(_callback_db(token), "masked", headers={"X-Talky-Token": token})
    refused = await _callback(_callback_db(token), token, headers={"X-Talky-Token": uuid4().hex})
    assert (accepted.status_code, refused.status_code) == (200, 401)


async def test_callback_cannot_target_another_workspaces_campaign(token, dialer):
    db = _callback_db(token, campaign_owner=OTHER_WORKSPACE)
    response = await _callback(db, token, campaign_id=CAMPAIGN)
    assert response.status_code == 404, response.text
    assert db.writes() == [] and dialer == []


@pytest.mark.parametrize("case", ["dnc_list", "opted_out_lead"])
async def test_callback_never_queues_a_do_not_call_number(token, dialer, case):
    lead = {"id": str(uuid4()), "tenant_id": WORKSPACE, "campaign_id": CAMPAIGN,
            "phone_number": PHONE, "status": "dnc"}
    db = _callback_db(token, dnc={"?column?": 1}) if case == "dnc_list" else _callback_db(token, leads=[lead])
    response = await _callback(db, token)
    assert response.status_code == 409, response.text
    assert response.json()["detail"]["error"] == "do_not_call"
    assert dialer == []
    assert [row["status"] for row in db.tables["leads"]] == ([] if case == "dnc_list" else ["dnc"])


# ---- 26. POST /connectors/salesforce/test ----------------------------------

SF_TEST = "/api/v1/connectors/salesforce/test"


@pytest.fixture
def salesforce_edge(monkeypatch):
    """A real encryption service and connector; only Salesforce's HTTP is faked."""
    monkeypatch.setattr(encryption, "_encryption_service",
                        encryption.TokenEncryptionService(key=Fernet.generate_key().decode()), raising=False)
    monkeypatch.setattr(salesforce_crm, "get_encryption_service", encryption.get_encryption_service, raising=False)
    state = SimpleNamespace(requests=[], status=200)

    def handler(request):
        state.requests.append(request)
        if state.status != 200:
            return httpx.Response(state.status, json=[{"message": "Session expired", "errorCode": "INVALID_SESSION_ID"}])
        if request.url.path.startswith("/id/"):
            return httpx.Response(200, json={"organization_id": "00DSYNTHETIC", "username": "sf@example.com"})
        return httpx.Response(200, json={"records": []})

    monkeypatch.setattr(salesforce_crm, "_async_client",
                        lambda **_kw: httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return state


def _connected_db(access_token, owner=WORKSPACE):
    cipher = encryption.get_encryption_service()
    return TableDB(
        connectors=[{"id": "conn-1", "tenant_id": owner, "type": "crm", "provider": "salesforce",
                     "status": "active", "created_at": "2026-01-01T00:00:00Z",
                     "config": {"instance_url": "https://org.example.com",
                                "identity_url": "https://login.example.com/id/00D/005"}}],
        connector_accounts=[{"id": "acc-1", "connector_id": "conn-1", "tenant_id": owner, "status": "active",
                             "access_token_encrypted": cipher.encrypt(access_token),
                             "refresh_token_encrypted": None, "refresh_state": "idle",
                             "token_expires_at": (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()}],
    )


async def _probe(db, user):
    app = build_app(salesforce.router, user=user, overrides={get_db_client: lambda: db})
    return await call(app, "POST", SF_TEST)


async def test_connection_test_uses_this_workspaces_stored_token(salesforce_edge):
    access = uuid4().hex
    response = await _probe(_connected_db(access), account())
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["ok"], body["org_id"], body["username"], body["instance_url"]) == (
        True, "00DSYNTHETIC", "sf@example.com", "https://org.example.com")
    assert {r.headers["authorization"] for r in salesforce_edge.requests} == {f"Bearer {access}"}
    assert salesforce_edge.requests[-1].url.path.endswith("/query")


async def test_connection_test_never_uses_another_workspaces_connector(salesforce_edge):
    response = await _probe(_connected_db(uuid4().hex, owner=OTHER_WORKSPACE), account())
    assert response.status_code == 200
    assert response.json()["ok"] is False and response.json()["error"]
    assert salesforce_edge.requests == []


@pytest.mark.parametrize("user,expected", [(None, 401), (account(role="readonly"), 403)])
async def test_connection_test_refuses_callers_without_the_right(salesforce_edge, user, expected):
    response = await _probe(_connected_db(uuid4().hex), user)
    assert response.status_code == expected, response.text
    assert salesforce_edge.requests == []


async def test_connection_test_reports_a_salesforce_refusal(salesforce_edge):
    salesforce_edge.status = 401
    access = uuid4().hex
    response = await _probe(_connected_db(access), account())
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is False and response.json()["error"].startswith("authentication:")
    assert access not in response.text


# ---- 27. POST /webhooks/secure/call/mark-spam ------------------------------

SPAM = "/api/v1/webhooks/secure/call/mark-spam"
CALL_ID, FOREIGN_CALL, LEAD_ID, FOREIGN_LEAD = (str(uuid4()) for _ in range(4))


@pytest.fixture
def webhook(monkeypatch):
    secrets_by_tenant = {WORKSPACE: uuid4().hex, OTHER_WORKSPACE: uuid4().hex}

    def stored(tenant_id, name):
        secret = secrets_by_tenant.get(tenant_id) if name == "call_mark_spam" else None
        return {"secret_key": secret} if secret else None

    db = TableDB(
        calls=[{"id": CALL_ID, "tenant_id": WORKSPACE, "lead_id": LEAD_ID},
               {"id": FOREIGN_CALL, "tenant_id": OTHER_WORKSPACE, "lead_id": FOREIGN_LEAD}],
        leads=[{"id": LEAD_ID, "tenant_id": WORKSPACE, "status": "pending"},
               {"id": FOREIGN_LEAD, "tenant_id": OTHER_WORKSPACE, "status": "pending"}],
    )
    container = SimpleNamespace(is_initialized=True, redis=None,
                                db_pool=FakePool(("FROM webhook_configs", stored)),
                                call_service=CallService(db_client=db))
    monkeypatch.setattr("app.core.container.get_container", lambda: container)
    monkeypatch.setattr(webhooks_secure, "_webhook_secret_manager", WebhookSecretManager())
    return SimpleNamespace(db=db, secrets=secrets_by_tenant)


async def _spam(webhook, body, *, tenant=WORKSPACE, secret=None, age=0, raw=None):
    content = raw if raw is not None else json.dumps(body).encode()
    stamp = int(time.time()) - age
    headers = {
        "X-Tenant-ID": tenant, "X-Webhook-Timestamp": str(stamp), "Content-Type": "application/json",
        "X-Webhook-Signature": compute_signature_with_timestamp(content, secret or webhook.secrets[WORKSPACE], stamp),
    }
    app = build_app(webhooks_secure.router, overrides={get_db_client: lambda: webhook.db})
    return await call(app, "POST", SPAM, content=content, headers=headers)


async def test_signed_mark_spam_marks_the_call_and_suppresses_the_lead(webhook):
    response = await _spam(webhook, {"call_id": CALL_ID, "reason": "spam"})
    assert response.status_code == 200, response.text
    assert response.json() == {"message": "Marked as spam", "call_id": CALL_ID, "lead_id": LEAD_ID}
    mine, theirs = webhook.db.tables["calls"]
    assert mine["outcome"] == "spam" and "outcome" not in theirs
    lead, foreign = webhook.db.tables["leads"]
    assert (lead["status"], lead["do_not_call"]) == ("dnc", True)
    assert foreign["status"] == "pending"
    for _table, _op, filters, _payload in webhook.db.writes():
        assert ("eq", "tenant_id", WORKSPACE) in filters


@pytest.mark.parametrize("case", ["wrong_secret", "expired", "claims_other_workspace"])
async def test_mark_spam_refuses_a_bad_signature(webhook, case):
    response = await _spam(
        webhook, {"call_id": CALL_ID},
        secret=uuid4().hex if case == "wrong_secret" else None,
        age=3600 if case == "expired" else 0,
        tenant=OTHER_WORKSPACE if case == "claims_other_workspace" else WORKSPACE,
    )
    assert response.status_code == 401, response.text
    assert webhook.db.writes() == []


@pytest.mark.parametrize("body,expected", [
    ({"call_id": FOREIGN_CALL}, 404),
    ({"lead_id": FOREIGN_LEAD}, 404),
    ({"call_id": CALL_ID, "lead_id": FOREIGN_LEAD}, 400),
])
async def test_mark_spam_cannot_touch_another_workspaces_records(webhook, body, expected):
    response = await _spam(webhook, body)
    assert response.status_code == expected, response.text
    assert webhook.db.tables["leads"][1]["status"] == "pending"
    assert "outcome" not in webhook.db.tables["calls"][1]
    assert webhook.db.tables["leads"][0]["status"] == "pending"


async def test_mark_spam_rejects_a_signed_body_that_is_not_json(webhook):
    response = await _spam(webhook, None, raw=b"not json")
    assert response.status_code == 400 and webhook.db.writes() == []
