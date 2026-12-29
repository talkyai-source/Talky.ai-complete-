"""Exercise an offline CSV batch through the buyer endpoints on local PostgreSQL."""
from __future__ import annotations

import hashlib
import secrets

import pytest

from app.domain.services.appsumo import codes
from app.domain.services.appsumo.licenses import DealError
from tests.integration.test_appsumo_http import (
    BASE, HEADERS, START, _body, _details, shop as shop,
)
from tests.integration.test_appsumo_pg import workspace_fixture as workspace_fixture

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


def _batch():
    raw = codes.generate(39, "sample-1", 2)
    return codes.parse_csv(raw), [s.split(",")[-1] for s in raw.decode().splitlines()[1:]]


async def _install(shop):
    batch, values = _batch()
    assert await codes.load_batch(shop.conn, batch) == 2
    shop.settings.appsumo_code_redemption_enabled = True
    shop.settings.appsumo_private_key = None
    return batch, values


async def _preview(shop, code, expected=200, tenant=None):
    reply = await shop.http.post(BASE + "/code", headers=HEADERS, json={
        "tenant_id": str(tenant or shop.tenant), "redemption_code": code,
    })
    assert reply.status_code == expected
    assert code not in reply.text and code not in str(reply.headers)
    if expected == 200:
        assert "no-store" in reply.headers["cache-control"]
        cookie = reply.headers["set-cookie"].lower()
        assert "httponly" in cookie and "secure" in cookie and "samesite=lax" in cookie
        assert reply.json() == {"result": "review"}
    return reply


async def _confirm(shop, expected=200):
    reply = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
    assert reply.status_code == expected
    return reply.json()


async def test_only_the_selected_route_can_start_a_redemption(shop):
    batch, values = _batch()
    await codes.load_batch(shop.conn, batch)
    assert not (await _details(shop))["code_redemption"]
    await _preview(shop, values[0], 404)
    shop.settings.appsumo_code_redemption_enabled = True
    assert (await shop.http.get(START)).status_code == 404
    assert (await _details(shop))["code_redemption"]
    shop.settings.appsumo_enabled = False
    await _preview(shop, values[0], 404)
    assert await _details(shop) == {"enabled": False}
    assert shop.contacts == []


async def test_code_requires_a_recent_owner_and_explicit_workspace_confirmation(shop):
    batch, values = await _install(shop)
    await _preview(shop, values[0], 403, shop.second_tenant)
    await _preview(shop, values[0].lower(), 409)
    await _preview(shop, "TL" + "Z" * 32, 409)
    bad = await shop.http.post(BASE + "/code", headers={"Origin": "https://other.invalid"},
                               json={"tenant_id": str(shop.tenant), "redemption_code": values[0]})
    assert bad.status_code == 403
    await _preview(shop, values[0])
    view = await _details(shop)
    assert view["pending"]["minutes"] == 10 and view["status"] == "none"
    assert await shop.conn.fetchval("SELECT minutes_allocated FROM tenants WHERE id=$1", shop.tenant) == 0
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_licenses WHERE tenant_id IS NOT NULL")
    assert await _confirm(shop) == {"result": "bound"}
    assert (await _details(shop))["usage"]["remaining_minutes"] == 10
    await _preview(shop, values[0], 409)
    await _confirm(shop, 409)
    assert await shop.conn.fetchval("SELECT count(*) FROM appsumo_events WHERE event_kind='bind'") == 1
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_claims")
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_license_refs WHERE fingerprint=$1",
                                       hashlib.sha256(values[0].encode()).digest())
    assert shop.contacts == []
    assert await codes.revoke_batch(shop.conn, batch) == 2
    assert await codes.revoke_batch(shop.conn, batch) == 0
    assert (await _details(shop))["status"] == "paused"
    await _preview(shop, values[1], 409)


async def test_code_ticket_cannot_be_transferred_or_reused_after_a_competing_confirmation(shop):
    _, values = await _install(shop)
    await _preview(shop, values[0])
    saved = list(shop.http.cookies.jar)
    assert len(saved) == 1
    session = shop.sid
    shop.sid = await shop.conn.fetchval(
        """INSERT INTO security_sessions(user_id,session_token_hash,expires_at)
           VALUES($1,$2,now()+interval '2 hours') RETURNING id""", shop.admin, secrets.token_hex(32))
    assert (await _details(shop))["pending"] is None
    await _confirm(shop, 409)
    await _preview(shop, values[0])
    assert await _confirm(shop) == {"result": "bound"}
    shop.sid = session
    shop.http.cookies.jar.set_cookie(saved[0])
    await _confirm(shop, 409)
    assert await shop.conn.fetchval("SELECT count(*) FROM appsumo_events WHERE event_kind='bind'") == 1


async def test_code_conflict_rolls_back_minutes_and_invalidates_no_other_ticket(shop):
    _, values = await _install(shop)
    await _preview(shop, values[0])
    await shop.conn.execute("UPDATE tenants SET plan_id='basic' WHERE id=$1", shop.tenant)
    assert (await _confirm(shop, 409))["error"]["code"] == "plan_conflict"
    assert (await _details(shop))["pending"]["version"] == "sample-1"
    await shop.conn.execute("UPDATE tenants SET plan_id=NULL WHERE id=$1", shop.tenant)
    assert await _confirm(shop) == {"result": "bound"}


async def test_batch_collision_or_unknown_version_does_not_import_any_rows(deal):
    batch, values = _batch()
    assert await codes.load_batch(deal.conn, batch) == 2
    for other in [batch, codes.parse_csv(codes.generate(39, "unknown", 1))]:
        with pytest.raises(DealError):
            await codes.load_batch(deal.conn, other)
    raw = codes.generate(39, "sample-1", 1) + f"39,sample-1,{values[1]}\n".encode()
    with pytest.raises(DealError):
        await codes.load_batch(deal.conn, codes.parse_csv(raw))
    assert await deal.conn.fetchval("SELECT count(*) FROM appsumo_licenses") == 2
    assert await deal.conn.fetchval("SELECT count(*) FROM appsumo_events") == 2


async def test_code_mode_rejects_automatic_events_and_mixed_tickets(shop):
    from app.domain.services.appsumo import oidc
    from tests.integration.test_appsumo_http import SIGNOUT

    signer = shop.settings.appsumo_private_key
    _, values = await _install(shop)
    assert (await shop.http.get(oidc.CALLBACK)).status_code == 404
    assert (await shop.http.post(BASE + "/webhooks", content=b"{}")).status_code == 404
    assert (await shop.http.post(SIGNOUT, data={"logout_token": "disabled"})).status_code == 404
    await _preview(shop, values[0])
    saved = list(shop.http.cookies.jar)
    shop.settings.appsumo_code_redemption_enabled = False
    shop.settings.appsumo_private_key = signer
    await _confirm(shop, 409)
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_licenses WHERE tenant_id IS NOT NULL")
    shop.http.cookies.jar.set_cookie(saved[0])
    shop.settings.appsumo_code_redemption_enabled = True
    assert await _confirm(shop) == {"result": "bound"}
    assert shop.contacts == []


async def test_code_rejects_a_changed_offer_and_a_withdrawn_preview(shop):
    batch, values = await _install(shop)
    await _preview(shop, values[0])
    body = {**_body(shop), "version": "other-offer"}
    response = await shop.http.post(BASE + "/claim", headers=HEADERS, json=body)
    assert response.status_code == 409 and response.json()["error"]["code"] == "terms_changed"
    assert (await _details(shop))["pending"]["version"] == "sample-1"
    assert await codes.revoke_batch(shop.conn, batch) == 2
    await _confirm(shop, 409)
    assert await shop.conn.fetchval("SELECT sum(minutes_allocated) FROM tenants WHERE id=$1", shop.tenant) == 0
    assert not await shop.conn.fetchval("SELECT EXISTS (SELECT FROM appsumo_events WHERE event_kind='bind')")
    assert shop.contacts == []


async def test_invalid_code_requires_recent_session_and_cannot_echo_input(shop):
    _, values = await _install(shop)
    await shop.conn.execute("UPDATE security_sessions SET created_at=now()-interval '11 minutes' WHERE id=$1", shop.sid)
    response = await _preview(shop, values[0], 403)
    assert response.json()["error"]["code"] == "recent_login_required"
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_claims")
