"""Local reviewer rehearsal with two real restricted logins and no external sends.

Run this test on its own disposable database using the same safeguards as the
automatic buyer journey. All addresses, codes, calls and plans are synthetic.
"""
import asyncio
from uuid import uuid4

import pytest

from app.domain.services.appsumo import codes
from tests.integration.test_appsumo_buyer import (
    _browser, _campaign_and_calls, _post, _recover, _signup, buyers as buyers,
)
from tests.integration.test_appsumo_http import BASE

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_one_code_two_owners_and_reviewer_session_lifecycle(buyers, monkeypatch):
    from app.core.config import get_settings

    shop = buyers
    settings = get_settings()
    monkeypatch.setattr(settings, "appsumo_code_redemption_enabled", True)
    raw = codes.generate(39, "sample-1", 1)
    batch = codes.parse_csv(raw)
    code = raw.decode().strip().split(",")[-1]
    async with shop.conn.transaction():
        await shop.conn.execute("SET LOCAL app.bypass_rls='on'")
        assert await codes.load_batch(shop.conn, batch) == 1

    async with _browser(shop, 221) as first, _browser(shop, 222) as second:
        clients = [first, second]
        people = []
        for i, http in enumerate(clients):
            person = await _signup(shop, http, "Review studio " + str(i + 1))
            people.append(person)
            assert (await http.get("/api/v1/admin/tenants")).status_code == 403
            assert (await http.get("/api/v1/admin/billing/appsumo/" + str(person.tenant))).status_code == 403
            me = await http.get("/api/v1/auth/me")
            assert me.status_code == 200 and me.json()["role"] == "tenant_admin"
            await _post(http, "billing/appsumo/code", {"tenant_id": str(person.tenant), "redemption_code": code})
            preview = await http.get(BASE)
            assert preview.status_code == 200 and code not in preview.text
            assert preview.json()["pending"]["minutes"] == 10 and preview.json()["status"] == "none"
        assert not await shop.conn.fetchval("SELECT EXISTS (SELECT FROM appsumo_licenses WHERE tenant_id IS NOT NULL)")
        barrier = asyncio.Barrier(2)

        async def attempt(index):
            await barrier.wait()
            return await clients[index].post(BASE + "/claim", json={
                "tenant_id": str(people[index].tenant), "version": "sample-1"})

        replies = await asyncio.gather(attempt(0), attempt(1))
        assert sorted(r.status_code for r in replies) == [200, 409]
        index = next(i for i, r in enumerate(replies) if r.status_code == 200)
        winner, outside = clients[index], clients[1 - index]
        reviewer = people[index]
        assert replies[index].json() == {"result": "bound"}
        assert replies[1 - index].json()["error"]["code"] == "invalid_code"
        assert await shop.conn.fetchval("SELECT count(*) FROM appsumo_events WHERE event_kind='bind'") == 1
        assert await shop.conn.fetchval("SELECT tenant_id FROM appsumo_licenses") == reviewer.tenant
        assert await shop.conn.fetchval("SELECT sum(minutes_allocated) FROM tenants") == 10
        assert (await outside.get(BASE)).json()["status"] == "none"
        assert str(reviewer.tenant) not in (await outside.get(BASE)).text
        # A workspace without a plan hits admission before the campaign lookup.
        # Grant it an independent code before probing isolation as a paying peer.
        unlicensed = people[1 - index]
        assert await shop.conn.fetchval(
            "SELECT minutes_allocated FROM tenants WHERE id=$1", unlicensed.tenant) == 0
        assert (await outside.post(f"/api/v1/campaigns/{uuid4()}/start")).status_code == 402
        peer_raw = codes.generate(39, "sample-1", 1)
        peer_batch = codes.parse_csv(peer_raw)
        async with shop.conn.transaction():
            await shop.conn.execute("SET LOCAL app.bypass_rls='on'")
            assert await codes.load_batch(shop.conn, peer_batch) == 1
        await _post(outside, "billing/appsumo/code", {
            "tenant_id": str(unlicensed.tenant), "redemption_code": peer_raw.decode().strip().split(",")[-1]})
        peer_result = await _post(outside, "billing/appsumo/claim", {
            "tenant_id": str(unlicensed.tenant), "version": "sample-1"})
        assert peer_result.json() == {"result": "bound"}
        assert await shop.conn.fetchval("SELECT count(*) FROM tenants WHERE minutes_allocated=10") == 2
        await _recover(shop, winner, reviewer)
        async with _browser(shop, 223) as restored, _browser(shop, 224) as returning:
            for http in (restored, returning):
                await _post(http, "auth/login", {"email": reviewer.email, "password": reviewer.phrase})
                status = (await http.get(BASE)).json()
                assert status["current"]["campaigns"] == 2 and status["current"]["concurrent_calls"] == 1
                assert status["usage"]["remaining_minutes"] == status["usage"]["included_minutes_left"] == 10
                assert (await http.get("/api/v1/admin/tenants")).status_code == 403
            await _campaign_and_calls(shop, restored, outside, reviewer)
            seen = await returning.get("/api/v1/campaigns/")
            assert seen.status_code == 200 and "Buyer support" in seen.text
            assert "Buyer support" not in (await outside.get("/api/v1/campaigns/")).text
            assert (await returning.post("/api/v1/auth/logout-all")).status_code == 200
            for http in (restored, returning):
                assert (await http.get("/api/v1/auth/me")).status_code == 401
                assert (await http.post("/api/v1/auth/refresh")).status_code == 401
        assert (await outside.get("/api/v1/auth/me")).status_code == 200
        async with shop.conn.transaction():
            await shop.conn.execute("SET LOCAL app.bypass_rls='on'")
            assert await codes.revoke_batch(shop.conn, batch) == 1
            assert await shop.conn.fetchval(
                "SELECT minutes_allocated FROM tenants WHERE id=$1", unlicensed.tenant) == 10
            assert await codes.revoke_batch(shop.conn, peer_batch) == 1
        assert not await shop.conn.fetchval("SELECT EXISTS (SELECT 1 FROM appsumo_licenses WHERE state='active')")
        assert await shop.conn.fetchval("SELECT sum(minutes_allocated) FROM tenants") == 0
        for table in ("billing_checkout_attempts", "topup_orders", "subscriptions", "paypal_subscriptions"):
            assert not await shop.conn.fetchval(f"SELECT EXISTS (SELECT 1 FROM {table})")
        assert not shop.contacts
