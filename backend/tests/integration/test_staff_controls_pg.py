"""Staff change a customer's plan, pause or stop a campaign and set up a line (PostgreSQL, CI only).

The routes run over HTTP as a restricted database role. Only the call hang-up sweep and the
Asterisk file writer are replaced: no phone system is contacted.
"""
import io
import zipfile
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from app.api.v1 import dependencies
from app.api.v1.dependencies import get_db_client, get_emergency_access
from app.api.v1.endpoints import call_limits, emergency_access, telephony_bridge
from app.api.v1.endpoints.admin import router as admin_router
from app.api.v1.endpoints.admin import staff_upkeep
from app.api.v1.endpoints.telephony_sip import trunks
from app.core import postgres_adapter
from app.core.security import tenant_isolation
from app.core.security.emergency_access import EmergencyAccess
from app.domain.services.appsumo import PAUSED_PLAN
from app.domain.services.telephony import lifecycle
from tests.helpers.support_db import require_test_dsn, support_db  # noqa: F401 - restricted database role

pytestmark = pytest.mark.integration
REASON = "Agreed with the customer by phone"


@pytest_asyncio.fixture
async def staff(support_db, monkeypatch):  # noqa: F811
    db = support_db
    db.app.include_router(admin_router, prefix="/api/v1")
    client = postgres_adapter.Client(db.pool)
    db.app.dependency_overrides[get_db_client] = lambda: client
    monkeypatch.setattr(postgres_adapter, "_DATABASE_URL", require_test_dsn())
    db.ended, db.files = [], []

    async def hang_up(campaign_id, tenant_id=None, **_):
        db.ended.append((str(campaign_id), str(tenant_id)))
        return {"status": "confirmed", "total_selected": 2, "confirmed": 2, "deferred": 0}

    async def write_file(row, *, active, previous_row=None, **_):
        db.files.append((row["id"], active))

    monkeypatch.setattr(telephony_bridge, "hangup_calls_for_campaign", hang_up)
    monkeypatch.setattr(trunks, "_sync_trunk_pjsip_config", write_file)
    monkeypatch.setenv("CONNECTOR_ENCRYPTION_KEY", "d" * 43 + "=")
    tenant_isolation.set_bypass_rls(True)  # what sign-in sets for a platform administrator
    await db.owner.execute("SET app.bypass_rls = 'on'")
    db.plan, db.second = "staff_" + uuid4().hex, "staff_" + uuid4().hex
    await db.owner.executemany(
        "INSERT INTO plans(id, name, price, minutes, concurrent_calls) VALUES($1, $2, $3, $4, 2)",
        [(db.plan, "Synthetic Basic", 19, 120), (db.second, "Synthetic Plus", 49, 500)])
    db.tenant = db.tenants["a"]
    try:
        yield db
    finally:
        ids = list({*db.tenants.values(), db.tenant})
        for table in ("paypal_subscriptions", "tenant_telephony_idempotency", "tenant_sip_trunks",
                      "stream_events", "campaigns"):
            await db.owner.execute(f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])", ids)
        await db.owner.execute("UPDATE tenants SET plan_id = NULL WHERE id = ANY($1::uuid[])", ids)
        await db.owner.execute("DELETE FROM plan_price_options WHERE plan_id = ANY($1::text[])", [db.plan, db.second])
        await db.owner.execute("DELETE FROM plans WHERE id = ANY($1::text[])", [db.plan, db.second])
        tenant_isolation.set_bypass_rls(False)


async def _row(db):
    return await db.owner.fetchrow("SELECT * FROM tenants WHERE id = $1", db.tenant)


async def _change(db, plan_id, person="staff", **extra):
    seen = extra.pop("seen", None) or (await _row(db))["updated_at"]
    return await db.http(person, "POST", f"/admin/tenants/{db.tenant}/plan", json={
        "plan_id": plan_id, "reason": REASON, "expected_updated_at": seen.isoformat(), **extra})


async def _reasons(db, action):
    return await db.owner.fetch(
        "SELECT metadata, tenant_id FROM audit_logs WHERE action = $1 AND actor_id = $2", action, db.users["staff"])


async def test_a_plan_change_gives_the_new_minutes_and_keeps_bought_ones(staff):
    db = staff
    # Its own workspace: the minutes ledger refuses deletes, so this one stays in the disposable database.
    db.tenant = await db.owner.fetchval(
        "INSERT INTO tenants(id, business_name, subscription_status) VALUES($1, 'Synthetic plan change', 'inactive') "
        "RETURNING id", uuid4())
    await db.owner.execute(
        "INSERT INTO billing_ledger(tenant_id, kind, minutes_delta) VALUES($1, 'topup', 40)", db.tenant)
    await db.owner.execute("UPDATE tenants SET minutes_used = 33 WHERE id = $1", db.tenant)
    response = await _change(db, db.plan)
    assert response.status_code == 200, response.text
    body, row = response.json(), await _row(db)
    assert body["changed"] is True and body["minutes_allocated"] == 120 and body["audit_event_id"]
    assert (row["plan_id"], row["minutes_allocated"], row["minutes_used"], row["subscription_status"]) == (
        db.plan, 120, 0, "active")
    assert await db.owner.fetchval(
        "SELECT sum(minutes_delta) FROM billing_ledger WHERE tenant_id = $1", db.tenant) == 40
    record, = await _reasons(db, "tenant_plan_changed")
    assert REASON in str(record["metadata"]) and record["tenant_id"] == db.tenant

    again = await _change(db, db.plan)
    assert again.status_code == 200 and again.json()["changed"] is False
    stale = await _change(db, db.second, seen=row["updated_at"] - timedelta(seconds=1))
    assert stale.status_code == 409 and (await _row(db))["plan_id"] == db.plan


async def test_pay_as_you_go_leaves_only_bought_minutes_and_a_suspension_stays(staff):
    db = staff
    assert (await _change(db, db.plan)).status_code == 200
    assert (await _change(db, "payg")).status_code == 200
    row = await _row(db)
    assert (row["plan_id"], row["minutes_allocated"], row["subscription_status"]) == ("payg", 0, "inactive")
    await db.owner.execute("UPDATE tenants SET subscription_status = 'suspended' WHERE id = $1", db.tenant)
    assert (await _change(db, db.second)).status_code == 200
    row = await _row(db)
    assert (row["plan_id"], row["subscription_status"]) == (db.second, "suspended")


async def test_a_plan_that_a_payment_provider_or_a_license_decides_is_not_changed(staff):
    db = staff
    assert (await _change(db, db.plan)).status_code == 200

    async def refused(code):
        before = await _row(db)
        response = await _change(db, db.second)
        assert response.status_code == 409 and code in response.text, response.text
        assert dict(await _row(db)) == dict(before)

    await db.owner.execute("UPDATE tenants SET stripe_subscription_id = 'sub_synthetic' WHERE id = $1", db.tenant)
    await refused("plan_managed_by_stripe")
    await db.owner.execute("UPDATE tenants SET stripe_subscription_id = NULL WHERE id = $1", db.tenant)

    option = uuid4()
    await db.owner.execute(
        """INSERT INTO plan_price_options(id, plan_id, stripe_price_id, stripe_product_id, kind, interval,
           amount_minor, currency, currency_exponent, provider_mode, active, verified_at)
           VALUES($1, $2, $3, $4, 'stripe', 'month', 1900, 'usd', 2, 'test', TRUE, NOW())""",
        option, db.plan, "price_" + option.hex, "prod_" + option.hex)
    await db.owner.execute(
        """INSERT INTO paypal_subscriptions(id, tenant_id, price_option_id, plan_id, provider_mode,
           paypal_plan_id, snapshot, status) VALUES($1, $2, $3, $4, 'test', 'P-SYNTHETIC', '{}'::jsonb, 'active')""",
        uuid4(), db.tenant, option, db.plan)
    await refused("plan_managed_by_paypal")
    await db.owner.execute("DELETE FROM paypal_subscriptions WHERE tenant_id = $1", db.tenant)

    if await db.owner.fetchval("SELECT EXISTS(SELECT 1 FROM plans WHERE id = $1)", PAUSED_PLAN):
        await db.owner.execute("UPDATE tenants SET plan_id = $2 WHERE id = $1", db.tenant, PAUSED_PLAN)
        await refused("plan_managed_by_appsumo")


async def test_only_offered_plans_can_be_given_and_only_by_staff(staff):
    db = staff
    unlimited = db.plan + "_0"
    await db.owner.execute("INSERT INTO plans(id, name, price, minutes) VALUES($1, 'Synthetic zero', 9, 0)", unlimited)
    try:
        listed = {plan["id"] for plan in (await db.http("staff", "GET", "/admin/plans")).json()["items"]}
        assert {db.plan, db.second, "payg"} <= listed
        assert not listed & {"payment_test", PAUSED_PLAN}
        for plan_id, status in (("payment_test", 400), (PAUSED_PLAN, 400), ("no-such-plan", 400), (unlimited, 409)):
            assert (await _change(db, plan_id)).status_code == status, plan_id
        for person in ("a_admin", "a_user"):
            assert (await _change(db, db.plan, person=person)).status_code == 403
            assert (await db.http(person, "GET", "/admin/plans")).status_code == 403
        assert (await _change(db, db.plan, reason="  ")).status_code == 422
        assert (await _row(db))["plan_id"] is None
    finally:
        await db.owner.execute("DELETE FROM plans WHERE id = $1", unlimited)


@pytest.mark.parametrize(("action", "status"), [("pause", "paused"), ("stop", "stopped")])
async def test_staff_end_one_campaign_in_the_customers_own_workspace(staff, action, status):
    db = staff
    campaign, other = await db.seed_campaign("a"), await db.seed_campaign("a", "Second")
    await db.owner.execute("UPDATE campaigns SET status = 'running' WHERE id = ANY($1::uuid[])", [campaign, other])
    path = f"/admin/campaigns/{campaign}/{action}"
    assert (await db.http("a_admin", "POST", path, json={"reason": REASON})).status_code == 403
    assert (await db.http("staff", "POST", path, json={})).status_code == 422
    response = await db.http("staff", "POST", path, json={"reason": REASON})
    assert response.status_code == 200, response.text
    assert db.ended == [(str(campaign), str(db.tenant))]
    states = dict(await db.owner.fetch("SELECT id, status FROM campaigns WHERE tenant_id = $1", db.tenant))
    assert states == {campaign: status, other: "running"}
    record, = await _reasons(db, f"staff_campaign_{action}_requested")
    assert REASON in str(record["metadata"]) and record["tenant_id"] == db.tenant
    assert (await db.http("staff", "POST", f"/admin/campaigns/{uuid4()}/{action}",
                          json={"reason": REASON})).status_code == 404


async def test_an_inbound_campaign_keeps_its_own_controls(staff):
    db = staff
    campaign = await db.seed_campaign("a")
    await db.owner.execute("SET session_replication_role = replica")
    await db.owner.execute("UPDATE campaigns SET status = 'running', direction = 'inbound' WHERE id = $1", campaign)
    await db.owner.execute("SET session_replication_role = origin")
    response = await db.http("staff", "POST", f"/admin/campaigns/{campaign}/pause", json={"reason": REASON})
    assert response.status_code == 409 and not db.ended


async def test_staff_give_a_workspace_a_line_and_switch_it(staff):
    db = staff
    secret = uuid4().hex
    line = {"trunk_name": "Customer line", "sip_domain": "sip.example.com", "auth_username": "synthetic",
            "auth_password": secret, "metadata": {"register": True}}
    path = f"/admin/tenants/{db.tenant}/sip-trunks"

    def key():
        return {"Idempotency-Key": uuid4().hex}

    assert (await db.http("a_admin", "POST", path, json=line, headers=key())).status_code == 403
    assert (await db.http("staff", "POST", path, json=line)).status_code == 422
    made = await db.http("staff", "POST", path, json=line, headers=key())
    assert made.status_code == 201, made.text
    assert secret not in made.text
    row = await db.owner.fetchrow("SELECT * FROM tenant_sip_trunks WHERE tenant_id = $1", db.tenant)
    assert str(row["id"]) == made.json()["id"] and row["is_active"] is False
    assert row["auth_password_encrypted"] and secret not in str(row["auth_password_encrypted"])
    for action, active in (("activate", True), ("deactivate", False)):
        response = await db.http("staff", "POST", f"/admin/sip-trunks/{row['id']}/{action}",
                                 json={"reason": REASON}, headers=key())
        assert response.status_code == 200 and response.json()["is_active"] is active, response.text
    assert db.files == [(row["id"], True), (row["id"], False)]
    assert await db.owner.fetchval("SELECT count(*) FROM tenant_sip_trunks WHERE tenant_id = $1", db.tenants["b"]) == 0
    assert (await db.http("staff", "POST", f"/admin/sip-trunks/{uuid4()}/activate",
                          json={"reason": REASON}, headers=key())).status_code == 404
    for action in ("staff_line_add_requested", "staff_line_activate_requested", "staff_line_deactivate_requested"):
        assert len(await _reasons(db, action)) == 1


async def test_nothing_changes_when_the_audit_record_cannot_be_written(staff, monkeypatch):
    db = staff
    campaign = await db.seed_campaign("a")
    await db.owner.execute("UPDATE campaigns SET status = 'running' WHERE id = $1", campaign)

    async def broken(*_, **__):
        raise RuntimeError("synthetic audit fault")

    monkeypatch.setattr(db.audit, "log_in_transaction", broken)
    before = dict(await _row(db))
    assert (await _change(db, db.plan)).status_code == 503
    with pytest.raises(RuntimeError, match="synthetic audit fault"):
        await db.http("staff", "POST", f"/admin/campaigns/{campaign}/pause", json={"reason": REASON})
    assert dict(await _row(db)) == before and not db.ended
    assert await db.owner.fetchval("SELECT status FROM campaigns WHERE id = $1", campaign) == "running"


async def test_an_approver_can_read_the_reason_and_only_an_open_request_can_be_denied(staff, monkeypatch):
    db = staff
    monkeypatch.setattr(dependencies, "get_db_client", lambda: postgres_adapter.Client(db.pool))
    db.app.include_router(emergency_access.router, prefix="/api/v1")
    db.app.dependency_overrides[get_emergency_access] = lambda: EmergencyAccess(db.pool)
    reason = f"Synthetic incident {uuid4()}, more than twenty characters"

    async def add(status):
        return str(await db.owner.fetchval(
            "INSERT INTO emergency_access_requests(requestor_id, scenario, justification, requested_access, status, "
            "expires_at) VALUES($1, 'security_incident', $2, ARRAY['users:read'], $3, now() + interval '1 hour') "
            "RETURNING request_id", db.users["a_admin"], reason, status))

    async def state(item):
        return await db.owner.fetchval("SELECT status FROM emergency_access_requests WHERE request_id = $1::uuid", item)

    waiting, approved, used = [await add(status) for status in ("pending", "approved", "used")]
    try:
        # The person who must approve did not make the request and is not among the approvers yet.
        detail = await db.http("staff", "GET", f"/admin/emergency/{waiting}")
        assert detail.status_code == 200 and detail.json()["justification"] == reason
        listed = (await db.http("staff", "GET", "/admin/emergency/requests")).json()["requests"]
        mine = {row["request_id"]: row for row in listed if row["justification"] == reason}
        assert {item: row["status"] for item, row in mine.items()} == {
            waiting: "pending", approved: "approved", used: "used"}
        only = (await db.http("staff", "GET", "/admin/emergency/requests?status=approved")).json()["requests"]
        assert approved in {row["request_id"] for row in only} and {row["status"] for row in only} == {"approved"}

        for item in (waiting, approved):
            answer = await db.http("staff", "POST", f"/admin/emergency/{item}/deny", json={"reason": REASON})
            assert answer.status_code == 200 and await state(item) == "denied"
        for item in (used, waiting):
            before = await state(item)
            answer = await db.http("staff", "POST", f"/admin/emergency/{item}/deny", json={"reason": REASON})
            assert answer.status_code == 409 and await state(item) == before
        missing = await db.http("staff", "POST", f"/admin/emergency/{uuid4()}/deny", json={"reason": REASON})
        assert missing.status_code == 404
        assert (await db.http("a_admin", "GET", "/admin/emergency/requests")).status_code == 403
    finally:
        await db.owner.execute("DELETE FROM emergency_access_requests WHERE justification = $1", reason)


async def test_limits_show_the_plans_calls_and_can_go_back_to_standard(staff, monkeypatch):
    db = staff
    db.app.include_router(call_limits.router, prefix="/api/v1")
    path = f"/admin/tenants/{db.tenant}/call-limits"
    try:
        await db.owner.execute("UPDATE tenants SET plan_id = $2 WHERE id = $1", db.tenant, db.plan)
        standard = (await db.http("staff", "GET", path)).json()
        # The plan sells two calls at once; ten was shown before, and saving the form would have granted ten.
        assert standard["is_default"] is True and standard["max_concurrent_calls"] == 2
        assert standard["max_call_duration_seconds"] == 3600 and standard["blocked_country_codes"] == []
        form = {key: value for key, value in standard.items() if key not in ("tenant_id", "is_default")}
        saved = await db.http("staff", "PUT", path, json={**form, "blocked_country_codes": ["GB"], "monthly_spend_cap": 25})
        assert saved.status_code == 200, saved.text
        own = (await db.http("staff", "GET", path)).json()
        assert own["max_concurrent_calls"] == 2 and own["blocked_country_codes"] == ["GB"] and "is_default" not in own
        # The panel sends back what it read, so what was read must be accepted again.
        fields = {key: own[key] for key in form}
        again = await db.http("staff", "PUT", path, json={**fields, "max_concurrent_calls": 3})
        assert again.status_code == 200, again.text
        assert {**(await db.http("staff", "GET", path)).json()}["max_concurrent_calls"] == 3

        # An outbound call follows the newest saved length, and none once the standard is back.
        for seconds in (300, 540):
            assert (await db.http("staff", "PUT", path, json={**fields, "max_call_duration_seconds": seconds})).status_code == 200
        monkeypatch.setattr("app.core.container.get_container", lambda: SimpleNamespace(db_pool=db.pool))

        async def length():
            call = SimpleNamespace(call_id="synthetic", _dialer_tenant_id=str(db.tenant), config=None)
            await lifecycle._apply_account_call_cap(call)
            return getattr(call, "_account_call_cap_seconds", None)

        assert await length() == 540
        assert (await db.http("a_admin", "POST", path + "/standard", json={"reason": REASON})).status_code == 403
        assert (await db.http("staff", "POST", path + "/standard", json={"reason": " "})).status_code == 422
        back = await db.http("staff", "POST", path + "/standard", json={"reason": REASON})
        assert back.status_code == 200 and back.json() == {"changed": True}
        assert await length() is None
        assert (await db.http("staff", "GET", path)).json() == standard
        assert (await db.http("staff", "POST", path + "/standard", json={"reason": REASON})).json() == {"changed": False}
        record, = await _reasons(db, "call_limits_set_to_standard")
        assert REASON in str(record["metadata"]) and record["tenant_id"] == db.tenant
        nobody = await db.http("staff", "POST", f"/admin/tenants/{uuid4()}/call-limits/standard", json={"reason": REASON})
        assert nobody.status_code == 404
    finally:
        await db.owner.execute("DELETE FROM tenant_call_limits WHERE tenant_id = $1", db.tenant)


async def test_many_old_security_events_are_closed_with_one_record(staff, monkeypatch):
    db, kind = staff, "synthetic_" + uuid4().hex
    monkeypatch.setattr(staff_upkeep, "CLOSE_AT_ONCE", 2)
    await db.owner.execute(
        """INSERT INTO security_events(event_type, severity, title, description, status, detection_source, tenant_id, created_at)
           SELECT $1, CASE WHEN n = 5 THEN 'HIGH' ELSE 'MEDIUM' END, 't', 'd',
                  CASE WHEN n = 1 THEN 'false_positive' ELSE 'open' END, 'test', $2,
                  now() - make_interval(days => CASE WHEN n = 6 THEN 0 ELSE 100 - n END)
             FROM generate_series(1, 6) n""", kind, db.tenant)

    async def close(**extra):
        return await db.http(extra.pop("person", "staff"), "POST", "/admin/security-events/events/close-many", json={
            "reason": REASON, "event_type": kind, "severity": "MEDIUM",
            "before": (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(), **extra})

    try:
        assert (await close(person="a_admin")).status_code == 403
        assert (await close(before="2026-12-01T00:00:00")).status_code == 422, "a time without a zone is refused"
        assert (await close()).json() == {"closed": 2, "remaining": 1}
        assert (await close()).json() == {"closed": 1, "remaining": 0}
        assert (await close()).json() == {"closed": 0, "remaining": 0}
        rows = await db.owner.fetch(
            "SELECT severity, status, resolution_notes, resolved_by FROM security_events WHERE event_type = $1 ORDER BY created_at", kind)
        # Already decided, the three old ones, the other severity, and the one from today.
        assert [(row["severity"], row["status"]) for row in rows] == [
            ("MEDIUM", "false_positive"), *[("MEDIUM", "resolved")] * 3, ("HIGH", "open"), ("MEDIUM", "open")]
        assert rows[1]["resolution_notes"] == REASON and rows[1]["resolved_by"] == db.users["staff"]
        records = [str(row["metadata"]) for row in await _reasons(db, "security_events_closed") if kind in str(row["metadata"])]
        assert len(records) == 2, "a run that closed nothing leaves no record"
    finally:
        await db.owner.execute("DELETE FROM security_events WHERE event_type = $1", kind)


async def test_held_minutes_are_listed_with_the_customer_and_the_cause(staff):
    db = staff
    call = await db.owner.fetchval(
        "INSERT INTO calls(tenant_id, phone_number, direction, status, billing_status, billing_hold_reason, duration_seconds) "
        "VALUES($1, '+12025550157', 'inbound', 'completed', 'held', 'provider_answer_ambiguous', 0) RETURNING id", db.tenant)
    try:
        answer = await db.http("staff", "GET", "/admin/billing-holds")
        assert answer.status_code == 200, answer.text
        row, = [item for item in answer.json()["items"] if item["call_id"] == str(call)]
        assert row["tenant_id"] == str(db.tenant) and row["tenant_name"] and row["hold_reason"] == "provider_answer_ambiguous"
        assert "5550157" not in answer.text, "the caller's number is not needed for this list"
        assert (await db.http("a_admin", "GET", "/admin/billing-holds")).status_code == 403
    finally:
        await db.owner.execute("DELETE FROM calls WHERE id = $1", call)


async def test_a_data_request_reads_every_table_and_only_this_customer(staff):
    """The unit tests use a stand-in connection; a query that PostgreSQL refuses only shows here."""
    db, other = staff, staff.tenants["b"]
    mine, theirs = "+12025550161", "+12025550162"
    made = []
    try:
        for tenant, number in ((db.tenant, mine), (db.tenant, theirs), (other, mine)):
            call = await db.owner.fetchval(
                "INSERT INTO calls(tenant_id, phone_number, direction, status) VALUES($1, $2, 'inbound', 'completed') "
                "RETURNING id", tenant, number)
            made.append(call)
            await db.owner.execute(
                "INSERT INTO call_guard_decisions(tenant_id, call_id, phone_number, decision) VALUES($1, $2, $3, 'allow')",
                tenant, str(call), number)
        ask = {"tenant_id": str(db.tenant), "phone": mine}
        answer = await db.http("staff", "POST", "/admin/dsar/preview", json=ask)
        assert answer.status_code == 200, answer.text
        found = answer.json()
        assert found["missing_tables"] == [] and found["issues"] == []
        assert (found["counts"]["calls"], found["counts"]["call_guard_decisions"]) == (1, 1)
        everything = await db.http("staff", "POST", "/admin/dsar/preview", json={"tenant_id": str(db.tenant), "whole_tenant": True})
        assert everything.status_code == 200 and everything.json()["counts"]["call_guard_decisions"] == 2

        file = await db.http("staff", "POST", "/admin/dsar/export", json=ask)
        assert file.status_code == 200, file.text
        with zipfile.ZipFile(io.BytesIO(file.content)) as package:
            text = "".join(package.read(name).decode("utf-8", "replace") for name in package.namelist())
        assert mine in text and str(made[0]) in text
        assert theirs not in text and str(made[1]) not in text and str(made[2]) not in text
        assert (await db.http("a_admin", "POST", "/admin/dsar/preview", json=ask)).status_code == 403
    finally:
        await db.owner.execute("DELETE FROM call_guard_decisions WHERE call_id = ANY($1::text[])", [str(item) for item in made])
        await db.owner.execute("DELETE FROM calls WHERE id = ANY($1::uuid[])", made)
