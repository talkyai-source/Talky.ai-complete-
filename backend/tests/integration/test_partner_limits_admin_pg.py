"""Staff list partners and read and save their limits (PostgreSQL, over HTTP, restricted role)."""
import json
from uuid import uuid4

import pytest
import pytest_asyncio

from app.api.v1.dependencies import get_db_client
from app.api.v1.endpoints import call_limits
from app.api.v1.endpoints.admin import partners
from app.core import postgres_adapter
from app.core.security import tenant_isolation
from tests.helpers.support_db import support_db  # noqa: F401 - restricted database role

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def partner_db(support_db):  # noqa: F811
    db = support_db
    db.app.include_router(partners.router, prefix="/api/v1/admin")
    db.app.include_router(call_limits.router, prefix="/api/v1")
    client = postgres_adapter.Client(db.pool)
    db.app.dependency_overrides[get_db_client] = lambda: client
    tenant_isolation.set_bypass_rls(True)  # what sign-in sets for a platform administrator
    await db.owner.execute("SET app.bypass_rls = 'on'")
    db.partner, db.account = uuid4(), db.tenants["a"]
    db.name = "Synthetic Partner " + uuid4().hex
    await db.owner.execute(
        "INSERT INTO white_label_partners(id, tenant_id, company_name) VALUES($1, $2, $3)",
        db.partner, db.account, db.name)
    try:
        yield db
    finally:
        await db.owner.execute("DELETE FROM partner_limits WHERE partner_id = $1", db.account)
        await db.owner.execute("DELETE FROM white_label_partners WHERE id = $1", db.partner)
        tenant_isolation.set_bypass_rls(False)


async def _limits(db, method, account=None, **kwargs):
    return await db.http("staff", method, f"/admin/partners/{account or db.account}/limits", **kwargs)


async def test_the_list_names_the_workspace_that_limits_are_kept_under(partner_db):
    db = partner_db
    response = await db.http("staff", "GET", "/admin/partners", params={"q": db.name})
    assert response.status_code == 200, response.text
    item, = response.json()["items"]
    assert (item["id"], item["account_id"]) == (str(db.partner), str(db.account))


async def test_standard_values_then_a_save_and_the_same_body_saves_again(partner_db):
    db = partner_db
    first = await _limits(db, "GET")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["is_default"] is True and body["aggregate_concurrent_calls"] == 100

    saved = await _limits(db, "PUT", json={**body, "aggregate_calls_per_minute": 30})
    assert saved.status_code == 200, saved.text
    read = (await _limits(db, "GET")).json()
    assert read["aggregate_calls_per_minute"] == 30 and "is_default" not in read
    # The panel sends back what it read, money columns included.
    again = await _limits(db, "PUT", json={**read, "aggregate_concurrent_calls": 4})
    assert again.status_code == 200, again.text
    assert await db.owner.fetchval(
        "SELECT count(*) FROM partner_limits WHERE partner_id = $1", db.account) == 1


async def test_every_save_is_recorded_with_the_old_and_the_new_values(partner_db):
    db = partner_db
    standard = (await _limits(db, "GET")).json()
    for minute in (30, 45):
        saved = await _limits(db, "PUT", json={**standard, "aggregate_calls_per_minute": minute})
        assert saved.status_code == 200, saved.text
    rows = await db.owner.fetch(
        """SELECT actor_id, resource_type, before_state::text AS before, after_state::text AS after
           FROM audit_logs WHERE tenant_id = $1 AND action = 'partner_limits_updated' ORDER BY created_at""",
        db.account)
    assert [(r["resource_type"], str(r["actor_id"])) for r in rows] == [
        ("partner_limits", str(db.users["staff"]))] * 2
    first, second = ((json.loads(r["before"] or "null"), json.loads(r["after"])) for r in rows)
    assert first[0] is None and first[1]["aggregate_calls_per_minute"] == 30
    assert (second[0]["aggregate_calls_per_minute"], second[1]["aggregate_calls_per_minute"]) == (30, 45)


async def test_a_save_that_cannot_be_recorded_is_not_kept(partner_db, monkeypatch):
    db = partner_db
    standard = (await _limits(db, "GET")).json()

    async def unavailable(*_args, **_kwargs):
        raise RuntimeError("synthetic")

    monkeypatch.setattr(call_limits.AuditLogger, "log_in_transaction", unavailable)
    with pytest.raises(RuntimeError):
        await _limits(db, "PUT", json={**standard, "aggregate_calls_per_minute": 30})
    assert await db.owner.fetchval("SELECT count(*) FROM partner_limits WHERE partner_id = $1", db.account) == 0


@pytest.mark.parametrize("link", ["child points to it", "marked as partner"])
async def test_a_partner_without_a_white_label_row_has_limits_too(partner_db, link):
    db, account = partner_db, partner_db.tenants["b"]
    if link == "child points to it":
        await db.owner.execute("UPDATE tenants SET partner_id = $2 WHERE id = $1", db.account, account)
    else:
        await db.owner.execute("UPDATE tenants SET is_partner = TRUE WHERE id = $1", account)
    try:
        assert (await _limits(db, "GET", account)).status_code == 200
    finally:
        await db.owner.execute("UPDATE tenants SET partner_id = NULL WHERE id = $1", db.account)


async def test_a_save_turns_a_switched_off_row_back_on(partner_db):
    db = partner_db
    assert (await _limits(db, "PUT", json={})).status_code == 200
    await db.owner.execute("UPDATE partner_limits SET is_active = FALSE WHERE partner_id = $1", db.account)
    assert (await _limits(db, "PUT", json={"aggregate_concurrent_calls": 7})).status_code == 200
    assert (await _limits(db, "GET")).json()["aggregate_concurrent_calls"] == 7


async def test_a_number_the_database_cannot_hold_is_refused(partner_db):
    response = await _limits(partner_db, "PUT", json={"aggregate_concurrent_calls": 3_000_000_000})
    assert response.status_code == 422, response.text


async def test_an_hourly_limit_below_the_minute_limit_is_refused_in_words(partner_db):
    db = partner_db
    response = await _limits(db, "PUT", json={"aggregate_calls_per_minute": 50, "aggregate_calls_per_hour": 10})
    assert response.status_code == 422, response.text
    assert "The hourly limit cannot be below the per-minute limit." in response.text


@pytest.mark.parametrize("which", ["partner row id", "ordinary workspace", "unknown"])
async def test_only_a_partner_workspace_has_limits(partner_db, which):
    db = partner_db
    account = {"partner row id": db.partner, "ordinary workspace": db.tenants["b"], "unknown": uuid4()}[which]
    for method, kwargs in (("GET", {}), ("PUT", {"json": {}})):
        response = await _limits(db, method, account, **kwargs)
        assert response.status_code == 404, response.text
        assert "Partner not found" in response.text
    assert await db.owner.fetchval("SELECT count(*) FROM partner_limits WHERE partner_id = $1", account) == 0
