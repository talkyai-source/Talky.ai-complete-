"""Closing new activations never stops deliveries, refunds or licenses already in use.

Two switches. APPSUMO_INTAKE_ENABLED admits new activations. APPSUMO_ENABLED
connects the partner at all, and stays on for as long as a license is in use.
"""
from __future__ import annotations

from uuid import uuid4

import pytest

from app.domain.services.appsumo import codes, oidc
from tests.integration.test_appsumo_http import (
    BASE, FRONTEND, HEADERS, START, _body, _details, _event, _prepare, _send_logout, _start, shop as shop,
)
from tests.integration.test_appsumo_pg import workspace_fixture as workspace_fixture

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
OFFER = "/api/v1/auth/appsumo/offer"
CLOSED = FRONTEND + "/appsumo?result=closed"


async def _claim(shop, expected=200):
    reply = await shop.http.post(BASE + "/claim", headers=HEADERS, json=_body(shop))
    assert reply.status_code == expected, reply.text
    return reply.json()


async def _resume(shop, expected=200):
    reply = await shop.http.post(BASE + "/resume", headers=HEADERS, json={"tenant_id": str(shop.tenant)})
    assert reply.status_code == expected, reply.text
    return reply.json()


async def test_switch_is_off_unless_someone_turns_it_on():
    from app.core.config import Settings

    assert Settings(_env_file=None, appsumo_enabled=True).appsumo_intake_enabled is False


async def test_closed_intake_refuses_every_new_start_without_contacting_the_partner(shop):
    shop.settings.appsumo_intake_enabled = False
    for path in (START, oidc.CALLBACK):
        reply = await shop.http.get(path, params={"iss": oidc.ISSUER, "appsumo_redemption": "x" * 40})
        assert reply.status_code == 303 and reply.headers["location"] == CLOSED
        assert "no-store" in reply.headers["cache-control"]
        assert oidc.SESSION not in shop.http.cookies and oidc.CLAIM not in shop.http.cookies
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_oauth_states")
    assert shop.contacts == []
    view = await _details(shop)
    assert view["enabled"] and view["intake_open"] is False and view["status"] == "none"


async def test_purchase_made_while_closed_stays_valid_and_activates_after_reopening(shop):
    shop.settings.appsumo_intake_enabled = False
    await _event(shop, "purchase", 1)
    await _event(shop, "activate", 2)
    assert await shop.conn.fetchval("SELECT state FROM appsumo_licenses WHERE tenant_id IS NULL") == "active"
    shop.settings.appsumo_intake_enabled = True
    reply = await shop.http.get(oidc.CALLBACK, params=await _start(shop))
    assert reply.headers["location"] == FRONTEND + "/appsumo?result=confirm"
    assert (await _details(shop))["intake_open"] is True
    assert await _claim(shop) == {"result": "bound"}
    assert (await _details(shop))["usage"]["remaining_minutes"] == 10


async def test_closing_between_review_and_confirmation_grants_nothing_and_keeps_the_ticket(shop):
    await _prepare(shop)
    shop.settings.appsumo_intake_enabled = False
    refused = await _claim(shop, 409)
    assert refused["error"]["code"] == "activation_closed"
    assert oidc.CLAIM in shop.http.cookies
    assert not await shop.conn.fetchval("SELECT count(*) FROM appsumo_licenses WHERE tenant_id IS NOT NULL")
    assert await shop.conn.fetchval("SELECT minutes_allocated FROM tenants WHERE id=$1", shop.tenant) == 0
    shop.settings.appsumo_intake_enabled = True
    assert await _claim(shop) == {"result": "bound"}


async def test_closed_intake_keeps_license_tier_change_refund_resume_and_sign_out_working(shop):
    await _prepare(shop)
    await _claim(shop)
    shop.settings.appsumo_intake_enabled = False
    assert (await _details(shop))["status"] == "active"
    old = shop.license_key
    shop.license_key = str(uuid4())
    await _event(shop, "upgrade", 3, tier=2, previous=old)
    assert (await _details(shop))["current"]["tier"] == 2
    await _send_logout(shop)
    await shop.conn.execute("INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',3)", shop.tenant)
    await _event(shop, "deactivate", 4, tier=2)
    paused = await _details(shop)
    assert paused["status"] == "paused" and paused["usage"]["purchased_minutes_left"] == 3
    assert await _resume(shop) == {"result": "resumed"}


async def test_code_entry_closes_with_the_same_switch_and_the_code_survives(shop):
    raw = codes.generate(39, "sample-1", 1)
    await codes.load_batch(shop.conn, codes.parse_csv(raw))
    code = raw.decode().strip().split(",")[-1]
    shop.settings.appsumo_code_redemption_enabled = True
    shop.settings.appsumo_intake_enabled = False
    body = {"tenant_id": str(shop.tenant), "redemption_code": code}
    refused = await shop.http.post(BASE + "/code", headers=HEADERS, json=body)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "activation_closed"
    assert code not in refused.text and oidc.CLAIM not in shop.http.cookies
    shop.settings.appsumo_intake_enabled = True
    assert (await shop.http.post(BASE + "/code", headers=HEADERS, json=body)).status_code == 200
    assert await _claim(shop) == {"result": "bound"}


async def test_fully_disconnected_buyer_still_sees_the_license_and_can_use_paid_minutes(shop):
    await _prepare(shop)
    assert (await _details(shop))["pending"]
    shop.settings.appsumo_enabled = False
    assert await _details(shop) == {"enabled": False}
    shop.settings.appsumo_enabled = True
    await _claim(shop)
    shop.settings.appsumo_enabled = False
    view = await _details(shop)
    assert view["status"] == "active" and view["intake_open"] is False and view["pending"] is None
    shop.settings.appsumo_enabled = True
    await _event(shop, "deactivate", 4)
    shop.settings.appsumo_enabled = False
    shop.settings.appsumo_private_key = None
    assert (await _details(shop))["status"] == "paused"
    assert await _resume(shop) == {"result": "resumed"}
    assert (await _details(shop))["prepaid_resumed"] is True


async def test_view_remembers_a_resumed_balance_until_the_plan_changes(shop):
    assert (await _details(shop))["prepaid_resumed"] is False
    await _prepare(shop)
    await _claim(shop)
    assert (await _details(shop))["prepaid_resumed"] is False
    await _event(shop, "deactivate", 4)
    assert (await _details(shop))["prepaid_resumed"] is False
    await _resume(shop)
    assert await _resume(shop) == {"result": "unchanged"}
    view = await _details(shop)
    assert view["status"] == "none" and view["prepaid_resumed"] is True
    await shop.conn.execute("UPDATE tenants SET plan_id='basic' WHERE id=$1", shop.tenant)
    assert (await _details(shop))["prepaid_resumed"] is False


async def test_another_workspace_never_inherits_the_resumed_marker(shop):
    await _prepare(shop)
    await _claim(shop)
    await _event(shop, "deactivate", 4)
    await _resume(shop)
    await shop.conn.execute("UPDATE tenants SET plan_id='payg' WHERE id=$1", shop.second_tenant)
    from app.domain.services.appsumo.account import account_view

    assert (await account_view(shop.conn, shop.second_tenant))["prepaid_resumed"] is False


async def _offer(shop):
    reply = await shop.http.get(OFFER)
    assert reply.status_code == 200 and "no-store" in reply.headers["cache-control"]
    return reply.json()


async def test_public_offer_shows_current_tiers_only_while_open(shop):
    offer = await _offer(shop)
    assert offer["open"] is True and offer["code_redemption"] is False
    assert [tier["tier"] for tier in offer["tiers"]] == sorted(tier["tier"] for tier in offer["tiers"])
    assert offer["tiers"][0] == {
        "partner_plan_name": "Sample 1", "tier": 1, "minutes": 10, "users": 2, "agents": 1,
        "campaigns": 2, "concurrent_calls": 1, "allow_topups": True,
    }
    shut = {"open": False, "code_redemption": False, "tiers": []}
    shop.settings.appsumo_intake_enabled = False
    assert await _offer(shop) == shut
    shop.settings.appsumo_intake_enabled, shop.settings.appsumo_enabled = True, False
    assert await _offer(shop) == shut


async def test_public_offer_uses_the_newest_terms_in_force(shop):
    from datetime import UTC, datetime, timedelta

    from app.domain.services.appsumo.licenses import publish
    from tests.integration.test_appsumo_pg import _tier

    now = datetime.now(UTC)
    await publish(shop.conn, [
        _tier(1, version="newer", minutes=25, effective_from=now - timedelta(minutes=1)),
        _tier(1, version="future", minutes=99, effective_from=now + timedelta(days=1)),
    ])
    first = [tier for tier in (await _offer(shop))["tiers"] if tier["tier"] == 1]
    assert [tier["minutes"] for tier in first] == [25]


async def test_public_offer_lists_every_plan_name_a_buyer_could_get(shop):
    """A grant is looked up by plan name and tier, so a shared tier number must not hide a plan."""
    from datetime import UTC, datetime, timedelta

    from app.domain.services.appsumo.licenses import publish
    from tests.integration.test_appsumo_pg import _tier

    await publish(shop.conn, [_tier(1, version="other", partner_plan_name="Another plan", minutes=77,
                                    effective_from=datetime.now(UTC) - timedelta(minutes=1))])
    first = {tier["partner_plan_name"]: tier["minutes"] for tier in (await _offer(shop))["tiers"] if tier["tier"] == 1}
    assert first == {"Sample 1": 10, "Another plan": 77}
