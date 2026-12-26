"""Support can trace one license by its exact key, and every search leaves a record."""
from __future__ import annotations

import secrets
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
import pytest_asyncio
from fastapi import FastAPI, Request

from app.api.v1.dependencies import CurrentUser, get_current_user
from app.api.v1.endpoints.admin import appsumo_lookup as admin
from app.core.config import Settings
from app.core.error_handlers import register_error_handlers
from app.domain.services.appsumo import codes
from app.domain.services.appsumo.licenses import apply_change, claim, issue_ticket
from app.domain.services.appsumo.webhook import key_digest
from app.domain.services.audit_logger import AuditLogger
from tests.integration.test_appsumo_pg import _event, workspace_fixture as workspace_fixture

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
PATH = "/api/v1/admin/billing/appsumo/lookup"


@pytest_asyncio.fixture
async def desk(deal, monkeypatch):
    db, app, pool = deal.conn, FastAPI(), object()
    register_error_handlers(app)
    app.include_router(admin.router, prefix="/api/v1/admin")
    operator = uuid4()
    await db.execute(
        """INSERT INTO user_profiles(id,email,role,is_active,is_verified,email_verified_at)
           VALUES ($1,$2,'platform_admin',true,true,now())""", operator, f"{operator}@example.invalid")
    session = await db.fetchval(
        """INSERT INTO security_sessions(user_id,session_token_hash,expires_at,mfa_verified)
           VALUES($1,$2,now()+interval '1 hour',true) RETURNING id""", operator, secrets.token_hex(32))
    state = SimpleNamespace(
        db=db, deal=deal, operator=operator, session=str(session),
        user=CurrentUser(str(operator), "operator@example.invalid", None, "platform_admin"),
        settings=Settings(_env_file=None, appsumo_enabled=True, appsumo_product_id=39))

    async def authenticate(request: Request):
        request.state.authenticated_session_id = state.session
        request.state.authenticated_user_id = state.user.id
        return state.user

    @asynccontextmanager
    async def lease(source, tenant, **opts):
        assert source is pool and tenant is None and opts["user_id"] == state.user.id
        async with db.transaction():
            yield db

    monkeypatch.setattr(admin, "acquire_with_tenant", lease)
    app.dependency_overrides[get_current_user] = authenticate
    app.dependency_overrides[admin.get_settings] = lambda: state.settings
    app.dependency_overrides[admin.get_db_client] = lambda: SimpleNamespace(pool=pool)
    app.dependency_overrides[admin.get_audit_logger] = lambda: AuditLogger(db_pool=None)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://example.invalid") as http:
        state.http = http
        yield state


async def _find(desk, value, expected=200):
    reply = await desk.http.post(PATH, json={"license_key": value})
    assert reply.status_code == expected, reply.text
    assert value.strip() not in reply.text
    if expected == 200:
        assert reply.headers["cache-control"] == "no-store"
    return reply.json()


async def _records(desk):
    return await desk.db.fetch(
        """SELECT actor_id,action,tenant_id,metadata FROM audit_logs
           WHERE action='appsumo_license_lookup' AND actor_id=$1""", desk.operator)


async def test_key_leads_to_its_workspace_and_the_search_is_recorded(desk):
    db, deal, key = desk.db, desk.deal, str(uuid4())
    purchase = replace(_event("purchase", 1), fingerprint=key_digest(key))
    await apply_change(db, purchase)
    waiting = (await _find(desk, key))["match"]
    assert waiting["state"] == "inactive" and waiting["tenant_id"] is None and waiting["workspace"] is None
    await apply_change(db, replace(purchase, kind="activate", event_ms=purchase.event_ms + 1))
    ticket = await issue_ticket(db, key_digest(key), "synthetic owner", 1, issued_at=100)
    await claim(db, ticket, deal.a, deal.admin)
    linked = (await _find(desk, f"  {key.upper()} "))["match"]
    assert linked["tenant_id"] == str(deal.a) and linked["workspace"] == "Example workspace"
    assert linked["state"] == "active" and linked["tier"] == 1 and not linked["replaced"] and not linked["refunded"]
    records = await _records(desk)
    assert len(records) == 2
    assert all(row["metadata"]["found"] for row in records)
    assert {row["metadata"]["workspace_id"] for row in records} == {None, str(deal.a)}
    assert key not in str([dict(row) for row in records]).lower()


async def test_replaced_key_and_refund_are_visible_to_support(desk):
    db, old, new = desk.db, str(uuid4()), str(uuid4())
    first = replace(_event("purchase", 1), fingerprint=key_digest(old))
    await apply_change(db, first)
    await apply_change(db, replace(first, kind="activate", event_ms=first.event_ms + 1))
    await apply_change(db, replace(_event("upgrade", 3, 2, old="any"), fingerprint=key_digest(new),
                                   previous=key_digest(old)))
    await apply_change(db, replace(_event("deactivate", 4, 2), fingerprint=key_digest(new), refund=True))
    before, after = (await _find(desk, old))["match"], (await _find(desk, new))["match"]
    assert before["replaced"] and not after["replaced"]
    assert after["refunded"] and after["state"] == "deactivated" and after["tier"] == 2


async def test_code_is_found_only_for_the_configured_product(desk):
    raw = codes.generate(39, "sample-1", 1)
    await codes.load_batch(desk.db, codes.parse_csv(raw))
    code = raw.decode().strip().split(",")[-1]
    assert (await _find(desk, code))["match"]["state"] == "active"
    desk.settings.appsumo_product_id = 40
    assert (await _find(desk, code))["match"] is None
    assert sorted(row["metadata"]["found"] for row in await _records(desk)) == [False, True]


async def test_partial_or_malformed_values_are_refused_without_a_search(desk):
    for value in ("TL", "1234", str(uuid4())[:-1], "%", "TL" + "1" * 32, "0" * 36):
        await _find(desk, value, 422)
    assert (await desk.http.post(PATH, json={"license_key": "x", "tenant_id": str(uuid4())})).status_code == 422
    assert not await _records(desk)


async def test_only_a_current_platform_admin_can_search(desk):
    key = str(uuid4())
    desk.user.role = "tenant_admin"
    await _find(desk, key, 403)
    desk.user.role = "platform_admin"
    saved, desk.session = desk.session, None
    await _find(desk, key, 401)
    desk.session = saved
    await desk.db.execute("UPDATE user_profiles SET role='user' WHERE id=$1", desk.operator)
    assert (await desk.http.post(PATH, json={"license_key": key})).status_code in {401, 403}
    assert not await _records(desk)


async def test_no_answer_without_an_audit_record(desk, monkeypatch):
    async def unavailable(*args, **kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(AuditLogger, "log_in_transaction", unavailable)
    reply = await desk.http.post(PATH, json={"license_key": str(uuid4())})
    assert reply.status_code == 503 and "match" not in reply.text


async def test_search_is_absent_while_the_partner_is_not_connected(desk):
    desk.settings.appsumo_enabled = False
    assert await _find(desk, str(uuid4())) == {"enabled": False}
    assert not await _records(desk)
