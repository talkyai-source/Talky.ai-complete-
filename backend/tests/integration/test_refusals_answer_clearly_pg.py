"""A value the database refuses must come back as a clear answer, not as a server error (PostgreSQL, CI only).

Found by calling every function on a real database: the unit tests use a stand-in connection,
which goes on after a refusal where PostgreSQL ends the whole step.
"""
from uuid import uuid4

import pytest
import pytest_asyncio

from app.api.v1.endpoints import call_limits, meetings, security_events
from app.api.v1.endpoints.telephony_sip import router as phone_router
from tests.helpers.support_db import support_db  # noqa: F401 - restricted database role

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def customer(support_db, monkeypatch):  # noqa: F811
    db = support_db
    monkeypatch.setenv("CONNECTOR_ENCRYPTION_KEY", "d" * 43 + "=")
    db.app.include_router(phone_router, prefix="/api/v1")
    await db.owner.execute("SET app.bypass_rls = 'on'")

    async def send(method, path, body, key=None):
        return await db.http("a_admin", method, "/telephony/sip" + path, json=body,
                             headers={"Idempotency-Key": key or uuid4().hex})

    db.send = send
    try:
        yield db
    finally:
        for table in ("tenant_route_policies", "tenant_codec_policies", "tenant_sip_trunks", "tenant_telephony_idempotency"):
            await db.owner.execute(f"DELETE FROM {table} WHERE tenant_id = $1", db.tenants["a"])


async def _line(db, name):
    answer = await db.send("POST", "/trunks", {"trunk_name": name, "sip_domain": "sip.example.com"})
    assert answer.status_code == 201, answer.text
    return answer.json()["id"]


async def test_a_line_name_that_exists_is_refused_with_its_reason(customer):
    db, key = customer, uuid4().hex
    first = await _line(db, "Main line")
    second = await _line(db, "Second line")
    for _ in range(2):  # the refused request keeps no claim, so the same key gives the same answer
        answer = await db.send("POST", "/trunks", {"trunk_name": "Main line", "sip_domain": "sip.example.net"}, key)
        assert answer.status_code == 409 and "already exists" in answer.text, answer.text
    renamed = await db.send("PATCH", f"/trunks/{second}", {"trunk_name": "Main line"})
    assert renamed.status_code == 409 and "already exists" in renamed.text, renamed.text
    assert {row["trunk_name"] for row in await db.owner.fetch(
        "SELECT trunk_name FROM tenant_sip_trunks WHERE tenant_id = $1", db.tenants["a"])} == {"Main line", "Second line"}
    assert first != second


async def test_a_phone_route_can_be_changed_and_a_wrong_one_is_explained(customer):
    db, line = customer, await _line(customer, "Main line")
    rule = {"policy_name": "UK calls", "route_type": "outbound", "match_pattern": "^\\+44", "target_trunk_id": line}
    missing = await db.send("POST", "/route-policies", {**rule, "target_trunk_id": str(uuid4())})
    assert missing.status_code == 400 and "invalid for this tenant" in missing.text, missing.text
    made = await db.send("POST", "/route-policies", rule)
    assert made.status_code == 201, made.text
    assert (await db.send("POST", "/route-policies", rule)).status_code == 409
    other, path = await _line(db, "Second line"), f"/route-policies/{made.json()['id']}"
    changed = await db.send("PATCH", path, {"target_trunk_id": other})
    assert changed.status_code == 200 and changed.json()["target_trunk_id"] == other, changed.text
    wrong = await db.send("PATCH", path, {"target_trunk_id": str(uuid4())})
    assert wrong.status_code == 400 and "invalid for this tenant" in wrong.text, wrong.text


async def test_a_sound_setting_name_that_exists_is_refused_with_its_reason(customer):
    db, body = customer, {"policy_name": "Standard sound", "allowed_codecs": ["PCMU"], "preferred_codec": "PCMU"}
    made = await db.send("POST", "/codec-policies", body)
    assert made.status_code == 201, made.text
    again = await db.send("POST", "/codec-policies", body)
    assert again.status_code == 409 and "already exists" in again.text, again.text


@pytest.mark.parametrize("kind,change", [("route-policies", {"priority": 5}), ("codec-policies", {"ptime_ms": 20})])
async def test_a_setting_that_does_not_exist_leaves_no_open_request(customer, kind, change):
    # The same request again (same key) must get the same answer, not "still processing".
    path = f"/{kind}/{uuid4()}"
    for method, target, body in (("PATCH", path, change), ("POST", path + "/activate", None)):
        key = uuid4().hex
        for _ in range(2):
            answer = await customer.send(method, target, body, key)
            assert answer.status_code == 404 and "does not exist" in answer.text, answer.text


async def test_wrong_dates_and_states_are_wrong_forms(support_db):  # noqa: F811
    db = support_db
    for router in (meetings.router, call_limits.router, security_events.router):
        db.app.include_router(router, prefix="/api/v1")
    meeting = await db.http("a_admin", "PUT", f"/meetings/{uuid4()}", json={"start_time": "next Tuesday"})
    assert meeting.status_code == 422, meeting.text
    booked = await db.http("a_admin", "POST", "/meetings/", json={"title": "Call", "start_time": "next Tuesday"})
    assert booked.status_code == 422, booked.text
    blocked = await db.http("staff", "POST", "/admin/dnc", json={"phone_number": "+442079460007", "expires_at": "never"})
    assert blocked.status_code == 400 and "not a valid date" in blocked.text, blocked.text
    state = await db.http("staff", "PATCH", f"/admin/security-events/events/{uuid4()}", json={"status": "somehow finished now"})
    assert state.status_code == 422, state.text
    event = await db.owner.fetchval(
        "INSERT INTO security_events (tenant_id, event_type, severity, title, description, detection_source) "
        "VALUES ($1, 'rate_limit_breach', 'LOW', 'synthetic', 'synthetic', 'test') RETURNING event_id", db.tenants["a"])
    try:
        nobody = await db.http("staff", "PATCH", f"/admin/security-events/events/{event}", json={"assigned_to": str(uuid4())})
        assert nobody.status_code == 400 and "does not exist" in nobody.text, nobody.text
    finally:
        await db.owner.execute("DELETE FROM security_events WHERE event_id = $1", event)
