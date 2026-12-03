"""The reminder ledger and outstanding checkout counts are visible under the runtime role."""
from uuid import uuid4

import pytest

from app.core.db_utils import acquire_with_tenant
from scripts import healthwatch as watch
from tests.integration.test_billing_checkout import billing_db, checkout_db  # noqa: F401
from tests.integration.test_billing_topup_events import topup_db, webhook_db  # noqa: F401

pytestmark = pytest.mark.integration


async def test_only_overdue_current_mode_bundles_and_current_mode_repairs_alert(topup_db, monkeypatch):
    f = topup_db
    monkeypatch.setattr(watch, "get_billing_mode", lambda: "test")
    before = await watch.check_card_payments(f.db.pool)
    order_id = f.order["id"]
    session = f"cs_test_{uuid4().hex}"
    async with acquire_with_tenant(f.db.admin, None) as conn:
        await conn.execute("""UPDATE topup_orders SET provider_session_id=$2,
            created_at=now()-INTERVAL '9 days' WHERE id=$1""", order_id, session)
        await conn.executemany("""INSERT INTO billing_ledger
            (tenant_id, kind, minutes_delta, provider_event_id) VALUES ($1,'topup',1,$2)""",
            [(f.db.tenant, "stripe-sweep:" + session),
             (f.db.tenant, "stripe-sweep:cs_live_" + uuid4().hex)])
    after = await watch.check_card_payments(f.db.pool)
    assert after["status"] == "alert"
    assert after["bundles_unfinished"] == before["bundles_unfinished"] + 1
    assert after["bundles_repaired_24h"] == before["bundles_repaired_24h"] + 1
    async with acquire_with_tenant(f.db.admin, None) as conn:
        await conn.execute("UPDATE topup_orders SET status='cancelled' WHERE id=$1", order_id)
    assert (await watch.check_card_payments(f.db.pool))["bundles_unfinished"] == before["bundles_unfinished"]


async def test_unknown_plan_past_expiry_is_reported_with_restricted_role(checkout_db, monkeypatch):
    f = checkout_db
    monkeypatch.setattr(watch, "get_billing_mode", lambda: "test")
    async with acquire_with_tenant(f.pool, None) as conn:
        await conn.execute(f'GRANT SELECT ON processed_webhook_events, topup_orders TO "{f.role}"')
    before = await watch.check_card_payments(f.service_pool)
    async with acquire_with_tenant(f.pool, None) as conn:
        await conn.execute("""INSERT INTO billing_checkout_attempts
            (id, tenant_id, price_option_id, request_hash, snapshot, stripe_session_id,
             status, provider_expires_at)
            VALUES ($1,$2,$3,repeat('a',64),'{}',$4,'unknown',now()-INTERVAL '2 hours')""",
            uuid4(), f.tenants[0], f.option, "cs_test_" + uuid4().hex)
    after = await watch.check_card_payments(f.service_pool)
    assert after["plans_unconfirmed"] == before["plans_unconfirmed"] + 1
    assert watch.fingerprint("card_payments", after).endswith(
        f":{after['bundles_unfinished']}+{after['plans_unconfirmed']}+{after['bundles_repaired_24h']}")


async def test_disabled_watch_skips_database_and_connection_failure_is_visible(monkeypatch):
    monkeypatch.setattr(watch, "get_billing_mode", lambda: "disabled")
    assert await watch.check_card_payments(None) == {"status": "ok", "mode": "disabled"}
    monkeypatch.setattr(watch, "get_billing_mode", lambda: "live")
    assert (await watch.check_card_payments(None))["status"] == "unavailable"
