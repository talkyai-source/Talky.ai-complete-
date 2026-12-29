"""Reconcile a single licensed workspace without treating missing observations as zero cost."""
import json
import secrets
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.v1.dependencies import CurrentUser, get_current_user
from app.api.v1.endpoints.admin import payment_reviews as admin
from app.core.config import Settings
from app.domain.services.appsumo.licenses import apply_change
from app.domain.services.appsumo.review import PAGE_SIZE, review_workspace
from app.domain.services.appsumo.webhook import parse_delivery
from app.domain.services.audit_logger import AuditLogger
from tests.integration.test_appsumo_pg import _bind, _event, workspace_fixture as workspace_fixture

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_review_separates_known_costs_from_unpriced_events_and_other_tenants(deal):
    db = deal.conn
    assert (await review_workspace(db, deal.b))["license"] is None
    await _bind(deal)
    first = await review_workspace(db, deal.a)
    assert first["license"]["tier"] == 1 and first["current"]["users"] == 2
    assert first["costs"]["coverage"] == "unavailable" and first["costs"]["known_subtotal_usd"] is None
    await db.execute(
        """INSERT INTO tenant_provider_cost_events(tenant_id,provider,provider_role,unit,quantity,api_key_fp,cost_usd)
           VALUES ($1,'Example','tts','characters',3,'private-synthetic',NULL),
                  ($2,'Example','llm','tokens',5,'private-synthetic',75)""", deal.a, deal.b)
    incomplete = (await review_workspace(db, deal.a))["costs"]
    assert incomplete["observed_events"] == 1 and incomplete["known_subtotal_usd"] is None
    await db.execute(
        """INSERT INTO tenant_provider_cost_events(tenant_id,provider,provider_role,unit,quantity,cost_usd,occurred_at)
           VALUES ($1,'Example','tts','characters',5,0.002312,now()),
                  ($1,'Example','llm','tokens',7,42,now()-interval '35 days')""", deal.a)
    await db.execute(
        """INSERT INTO billing_ledger(tenant_id,kind,minutes_delta)
           VALUES ($1,'topup',20),($1,'refund',-3),($2,'topup',71)""", deal.a, deal.b)
    review = await review_workspace(db, deal.a)
    assert review["costs"]["coverage"] == "partial"
    assert review["costs"]["known_subtotal_usd"] == "0.002312"
    assert review["costs"]["priced_events"] == 1 and review["costs"]["observed_events"] == 2
    assert review["usage"]["purchased_minutes_left"] == 17
    assert {m["kind"]: m["minutes"] for m in review["movements"]} == {"refund": -3, "topup": 20}
    assert "private-synthetic" not in str(review)
    assert str(deal.b) not in str(review)
    assert review["history"][0]["actor_id"] == deal.admin
    assert set(review["history"][0]) == {
        "event_kind", "version", "refund", "result", "recorded_at", "occurred_at", "actor_id",
    }


@pytest.mark.asyncio
async def test_history_keeps_deactivation_and_refund_distinct_and_paginates(deal):
    db = deal.conn
    await _bind(deal)
    for n in range(PAGE_SIZE + 2):
        assert await apply_change(db, _event("purchase", 10 + n)) == "stale"
    await apply_change(db, replace(_event("deactivate", 99), refund=True))
    first = await review_workspace(db, deal.a)
    assert first["status"] == "paused" and first["license"]["state"] == "deactivated"
    assert first["history"][0]["refund"] is True
    assert len(first["history"]) == PAGE_SIZE and first["next_offset"] == PAGE_SIZE
    second = await review_workspace(db, deal.a, first["next_offset"])
    assert second["next_offset"] is None and len(second["history"]) == 6
    assert sum(int(r["refund"]) for r in first["history"] + second["history"]) == 1
    assert second["history"][-1]["event_kind"] == "purchase"


@pytest.mark.parametrize("reason,flag", [("Refunded by customer", True), ("Upgraded by customer", False),
                                          ("Other reason", False), (None, False)])
def test_only_explicit_partner_refund_is_classified_as_refund(reason, flag):
    body = json.dumps({
        "license_key": str(uuid4()), "created_at": 1767225600000, "event": "deactivate", "tier": 1,
        "extra": {"reason": reason},
    }).encode()
    assert parse_delivery(body, 9).change.refund is flag


@pytest.mark.asyncio
async def test_staff_view_requires_current_platform_session_and_keeps_proofs_private(deal, monkeypatch):
    db, app = deal.conn, FastAPI()
    await _bind(deal)
    app.include_router(admin.router, prefix="/api/v1/admin")
    path = "/api/v1/admin/billing/appsumo/" + str(deal.a)
    operator = uuid4()
    await db.execute(
        """INSERT INTO user_profiles(id,email,role,is_active,is_verified,email_verified_at)
           VALUES ($1,$2,'platform_admin',true,true,now())""", operator, f"{operator}@example.invalid")
    session_id = await db.fetchval(
        """INSERT INTO security_sessions(user_id,session_token_hash,expires_at,mfa_verified)
           VALUES($1,$2,now()+interval '1 hour',true) RETURNING id""", operator, secrets.token_hex(32))
    current = CurrentUser(str(operator), "operator@example.invalid", None, "tenant_admin")
    state = {"session": None}
    pool = object()

    async def authenticate(request: Request):
        request.state.authenticated_session_id = state["session"]
        request.state.authenticated_user_id = current.id
        return current

    @asynccontextmanager
    async def lease(source, tenant, **opts):
        assert source is pool and tenant is None and opts["user_id"] == current.id
        async with db.transaction():
            yield db

    monkeypatch.setattr(admin, "acquire_with_tenant", lease)
    app.dependency_overrides[get_current_user] = authenticate
    app.dependency_overrides[admin.get_settings] = lambda: Settings(_env_file=None, appsumo_enabled=True)
    app.dependency_overrides[admin.get_db_client] = lambda: SimpleNamespace(pool=pool)
    app.dependency_overrides[admin.get_audit_logger] = lambda: AuditLogger(db_pool=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://example.invalid") as http:
        assert (await http.get(path)).status_code == 403
        current.role = "platform_admin"
        assert (await http.get(path)).status_code == 401
        state["session"] = str(session_id)
        for invalid in (-1, 10_001, "all", "2.5"):
            assert (await http.get(path, params={"offset": invalid})).status_code == 422
        last = await http.get(path, params={"offset": 10_000})
        assert last.status_code == 200
        assert last.json()["history"] == [] and last.json()["next_offset"] is None
        response = await http.get(path)
        assert response.status_code == 200, response.text
        assert 0 < len(response.json()["history"]) <= PAGE_SIZE
        assert (await http.get(path, params={"limit": 100_000})).json()["history"] == response.json()["history"]
        assert response.headers["cache-control"] == "no-store"
        assert response.json()["current"]["version"] == "sample-1"
        for private in ("fingerprint", "buyer_digest", "receipt", "ticket", "license_key", "api_key_fp"):
            assert private not in response.text
        seen = await db.fetch("SELECT event_type,metadata FROM audit_logs WHERE action='appsumo_license_review' AND actor_id=$1", operator)
        assert len(seen) == 3 and all(str(deal.a) in str(row["metadata"]) for row in seen)
        await db.execute("UPDATE security_sessions SET revoked=true,revoked_at=now() WHERE id=$1", session_id)
        assert (await http.get(path)).status_code == 401
