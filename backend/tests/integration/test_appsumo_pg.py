"""Exercise real RLS, claim, refund and metering transactions on a migrated local database."""
import os
from dataclasses import replace
from datetime import UTC, datetime
from types import SimpleNamespace
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from app.core.db import _register_jsonb_codecs
from app.domain.services.appsumo.catalog import DealTier
from app.domain.services.appsumo.licenses import (
    Change, DealError, apply_change, claim, fingerprint, issue_ticket, publish, read_grant,
)
from app.domain.services.minutes_quota import compute_minutes_status

pytestmark = pytest.mark.integration


def _dsn():
    raw = os.environ.get("TEST_DATABASE_URL")
    if not raw:
        pytest.skip("Requires a disposable TEST_DATABASE_URL")
    target = urlsplit(raw)
    if target.hostname not in {"localhost", "127.0.0.1"} or not target.path.endswith("_test"):
        pytest.fail("AppSumo tests run only against a disposable localhost *_test database")
    return raw


def _tier(n=1, **overrides):
    parameters = dict(
        version=f"sample-{n}", partner_plan_name=f"Sample {n}", tier=n,
        effective_from=datetime(2025, 1, 1, tzinfo=UTC), minutes=n * 10,
        agents=n, users=n, campaigns=n + 1, concurrent_calls=n, allow_topups=True,
    )
    return DealTier(**{**parameters, **overrides})


def _event(kind="purchase", iteration=1, n=1, *, old=None, ref="one"):
    return Change(kind=kind, fingerprint=fingerprint(ref), previous=fingerprint(old) if old else None,
                  event_ms=1767225600000 + iteration, purchased_at=datetime(2026, 1, 1, tzinfo=UTC),
                  tier=n, partner_plan_name=f"Sample {n}")


@pytest_asyncio.fixture(name="deal")
async def workspace_fixture():
    conn = await asyncpg.connect(_dsn(), timeout=5, command_timeout=15)
    await _register_jsonb_codecs(conn)
    outer = conn.transaction()
    await outer.start()
    try:
        role = 'deal_test_' + uuid4().hex
        await conn.execute(f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS')
        await conn.execute(f'GRANT USAGE ON SCHEMA public TO "{role}"')
        await conn.execute(f'GRANT SELECT,INSERT,UPDATE,DELETE ON ALL TABLES IN SCHEMA public TO "{role}"')
        await conn.execute(f'GRANT USAGE,SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}"')
        await conn.execute(f'SET LOCAL ROLE "{role}"')
        assert not await conn.fetchval("SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user")
        await conn.execute("SET LOCAL app.bypass_rls='on'")
        a, b, admin, other, member = (uuid4() for _ in range(5))
        for tenant in (a, b):
            await conn.execute("INSERT INTO tenants(id,business_name) VALUES ($1,'Example workspace')", tenant)
        for user_id, tenant, user_role in ((admin, a, 'tenant_admin'), (member, a, 'user'), (other, b, 'tenant_admin')):
            await conn.execute(
                """INSERT INTO user_profiles(id,email,tenant_id,role,is_active,is_verified,email_verified_at)
                   VALUES ($1,$2,$3,$4,true,true,now())""", user_id, f"{user_id}@example.invalid", tenant, user_role)
            await conn.execute(
                """INSERT INTO tenant_users(user_id,tenant_id,role_id,is_primary,status)
                   SELECT $1,$2,id,true,'active' FROM roles WHERE name=$3""", user_id, tenant, user_role)
        await publish(conn, [_tier(users=2), _tier(2)])
        yield SimpleNamespace(conn=conn, a=a, b=b, admin=admin, member=member, other=other)
    finally:
        await outer.rollback()
        await conn.close()


async def _prepare(deal):
    assert await apply_change(deal.conn, _event()) == "applied"
    assert await apply_change(deal.conn, _event("activate", 2)) == "applied"
    return await issue_ticket(deal.conn, fingerprint("one"), "synthetic owner", 1, issued_at=100)


async def outbound_campaigns(deal):
    return {
        tenant: await deal.conn.fetchval(
            "INSERT INTO campaigns(tenant_id,name) VALUES($1,'Usage') RETURNING id", tenant)
        for tenant in (deal.a, deal.b)
    }


async def _bind(deal):
    return await claim(deal.conn, await _prepare(deal), deal.a, deal.admin)


@pytest.mark.asyncio
async def test_approved_tiers_are_immutable_not_offered_as_regular_plans(deal):
    db = deal.conn
    await publish(db, [_tier(users=2)])
    with pytest.raises(DealError, match="version_conflict"):
        await publish(db, [_tier(minutes=99)])
    assert await db.fetchval("SELECT minutes FROM appsumo_tiers WHERE version='sample-1'") == 10
    assert await db.execute("UPDATE appsumo_tiers SET minutes=99 WHERE version='sample-1'") == 'UPDATE 0'
    assert not await db.fetchval("SELECT count(*) FROM plan_price_options WHERE plan_id LIKE 'appsumo-%'")
    assert await read_grant(db, deal.a) is None


@pytest.mark.asyncio
async def test_claim_requires_current_verified_workspace_admin_and_cannot_transfer(deal):
    db = deal.conn
    ticket = await _prepare(deal)
    for user, tenant in ((deal.member, deal.a), (deal.admin, deal.b), (deal.other, deal.a)):
        with pytest.raises(DealError, match="owner_required"):
            await claim(db, ticket, tenant, user)
    await db.execute("UPDATE user_profiles SET is_verified=false WHERE id=$1", deal.admin)
    with pytest.raises(DealError, match="owner_required"):
        await claim(db, ticket, deal.a, deal.admin)
    await db.execute("UPDATE user_profiles SET is_verified=true WHERE id=$1", deal.admin)
    assert await claim(db, ticket, deal.a, deal.admin) == "bound"
    with pytest.raises(DealError, match="invalid_ticket"):
        await claim(db, ticket, deal.a, deal.admin)
    again = await issue_ticket(db, fingerprint("one"), "synthetic owner", 1, issued_at=100)
    with pytest.raises(DealError, match="already_bound"):
        await claim(db, again, deal.b, deal.other)
    assert await claim(db, again, deal.a, deal.admin) == "unchanged"
    assert await db.fetchval("SELECT count(*) FROM appsumo_events WHERE event_kind='bind'") == 1
    assert await db.fetchval("SELECT minutes_allocated FROM tenants WHERE id=$1", deal.a) == 10
    assert await db.fetchval("SELECT minutes_allocated FROM tenants WHERE id=$1", deal.b) == 0


@pytest.mark.asyncio
async def test_forced_rls_even_for_a_role_with_table_grants(deal):
    db = deal.conn
    await _bind(deal)
    await db.execute("SET LOCAL app.bypass_rls='off'")
    for tenant, count in [(deal.b, 0), (deal.a, 1)]:
        await db.execute("SELECT set_config('app.current_tenant_id',$1,true)", str(tenant))
        assert await db.fetchval("SELECT count(*) FROM appsumo_licenses") == count
        assert await db.fetchval("SELECT count(*) FROM appsumo_tiers") == count
        assert await db.fetchval("SELECT count(*) FROM appsumo_events") == 0
        assert await db.fetchval("SELECT count(*) FROM appsumo_license_refs") == 0
        assert await db.execute("UPDATE appsumo_licenses SET state='deactivated'") == "UPDATE 0"
        assert await read_grant(db, deal.b) is None
    assert (await read_grant(db, deal.a))["minutes"] == 10


@pytest.mark.asyncio
async def test_paid_or_suspended_account_never_replaced(deal):
    db = deal.conn
    ticket = await _prepare(deal)
    await db.execute("UPDATE tenants SET plan_id='basic',subscription_status='active',minutes_allocated=87 WHERE id=$1", deal.a)
    with pytest.raises(DealError, match="plan_conflict"):
        await claim(db, ticket, deal.a, deal.admin)
    assert await db.fetchval("SELECT minutes_allocated FROM tenants WHERE id=$1", deal.a) == 87
    await db.execute("UPDATE tenants SET status='suspended',minutes_allocated=0,plan_id=NULL WHERE id=$1", deal.a)
    with pytest.raises(DealError, match="account_unavailable"):
        await claim(db, ticket, deal.a, deal.admin)
    assert await read_grant(db, deal.a) is None


@pytest.mark.asyncio
async def test_upgrade_old_key_and_duplicate_delivery_cannot_double_grant_or_revoke(deal):
    db = deal.conn
    await _bind(deal)
    before = await db.fetchval("SELECT allowance_anchor_at FROM tenants WHERE id=$1", deal.a)
    upgrade = _event("upgrade", 4, 2, old="one", ref="two")
    assert await apply_change(db, upgrade) == "applied"
    assert await apply_change(db, upgrade) == "duplicate"
    assert await apply_change(db, _event("deactivate", 5)) == "stale"
    with pytest.raises(DealError, match="ambiguous_order"):  # a refund is never filed away unseen
        await apply_change(db, _event("deactivate", 3, 2, ref="two"))
    assert (await read_grant(db, deal.a))["minutes"] == 20
    assert await db.fetchval("SELECT allowance_anchor_at FROM tenants WHERE id=$1", deal.a) == before
    with pytest.raises(DealError, match="inactive_license"):
        await issue_ticket(db, fingerprint("one"), "synthetic owner", 1, issued_at=100)
    assert await apply_change(db, _event("downgrade", 6, 1, old="two", ref="three")) == "applied"
    assert (await read_grant(db, deal.a))["tier"] == 1
    assert await db.fetchval("SELECT count(*) FROM appsumo_licenses WHERE tenant_id=$1", deal.a) == 1


@pytest.mark.asyncio
async def test_a_tier_change_for_an_ended_license_is_never_confirmed(deal):
    await _bind(deal)
    assert await apply_change(deal.conn, _event("deactivate", 4)) == "applied"
    for event in (_event("upgrade", 5, 2, old="one", ref="two"), _event("downgrade", 3, 1, old="one", ref="three")):
        with pytest.raises(DealError, match="ambiguous_order"):
            await apply_change(deal.conn, event)
    assert await read_grant(deal.conn, deal.a) is None
    assert await deal.conn.fetchval("SELECT count(*) FROM appsumo_license_refs") == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("claimed", [True, False], ids=["claimed", "not claimed"])
async def test_refund_that_arrives_before_the_missed_upgrade_ends_the_old_key_too(deal, claimed):
    """We miss the upgrade, the buyer refunds the new key, then the upgrade is sent again."""
    db = deal.conn
    ticket = await _prepare(deal)
    if claimed:
        await claim(db, ticket, deal.a, deal.admin)
        await db.execute("INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',7)", deal.a)
    assert await apply_change(db, _event("deactivate", 9, 2, ref="two")) == "applied"
    upgrade = _event("upgrade", 5, 2, old="one", ref="two")
    assert await apply_change(db, upgrade) == "applied"
    assert await apply_change(db, upgrade) == "duplicate"
    # AppSumo ends the old key once the upgrade is accepted; nothing is left to end.
    assert await apply_change(db, _event("deactivate", 10)) == "stale"
    assert await read_grant(db, deal.a) is None
    assert await db.fetchval("SELECT count(*) FROM appsumo_licenses WHERE state<>'deactivated'") == 0
    for ref in ("one", "two"):
        with pytest.raises(DealError, match="inactive_license"):
            await issue_ticket(db, fingerprint(ref), "synthetic owner", 2, issued_at=200)
    if claimed:
        after = await compute_minutes_status(db, str(deal.a))
        assert (after.allocated, after.remaining_minutes) == (7, 7)
    else:
        with pytest.raises(DealError):
            await claim(db, ticket, deal.a, deal.admin)


@pytest.mark.asyncio
async def test_upgrade_to_a_key_another_workspace_uses_changes_nothing(deal):
    db = deal.conn
    await _bind(deal)
    await apply_change(db, _event("purchase", 1, 2, ref="two"))
    await apply_change(db, _event("activate", 2, 2, ref="two"))
    other = await issue_ticket(db, fingerprint("two"), "second synthetic owner", 2, issued_at=100)
    await claim(db, other, deal.b, deal.other)
    assert await apply_change(db, _event("deactivate", 6, 2, ref="two")) == "applied"
    with pytest.raises(DealError, match="key_conflict"):
        await apply_change(db, _event("upgrade", 5, 2, old="one", ref="two"))
    assert (await read_grant(db, deal.a))["tier"] == 1


@pytest.mark.asyncio
async def test_refund_revokes_grant_keeps_paid_balance_and_cannot_be_undone_by_delayed_activation(deal):
    db = deal.conn
    await _bind(deal)
    await db.execute("INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',7)", deal.a)
    before = await compute_minutes_status(db, str(deal.a))
    assert (before.allocated, before.remaining_minutes) == (17, 17)
    event = _event("deactivate", 6)
    assert await apply_change(db, event) == "applied"
    assert await apply_change(db, event) == "duplicate"
    assert await apply_change(db, replace(_event("activate", 2), event_ms=event.event_ms-1)) == "stale"
    assert await read_grant(db, deal.a) is None
    after = await compute_minutes_status(db, str(deal.a))
    assert (after.allocated, after.remaining_minutes) == (7, 7)
    assert await db.fetchval("SELECT SUM(minutes_delta) FROM billing_ledger WHERE tenant_id=$1", deal.a) == 7
    assert not await db.fetchval("SELECT COUNT(*) FROM subscriptions WHERE tenant_id=$1", deal.a)


@pytest.mark.asyncio
async def test_expired_and_replaced_activation_tickets_grant_nothing(deal):
    db = deal.conn
    ticket = await _prepare(deal)
    await db.execute("""UPDATE appsumo_claims SET created_at=now()-interval '20 min',
                        expires_at=now()-interval '5 min' WHERE ticket=$1""", fingerprint(ticket))
    with pytest.raises(DealError, match="invalid_ticket"):
        await claim(db, ticket, deal.a, deal.admin)
    fresh = await issue_ticket(db, fingerprint("one"), "synthetic owner", 1, issued_at=100)
    await apply_change(db, _event("upgrade", 4, 2, old="one", ref="two"))
    with pytest.raises(DealError, match="inactive_license"):
        await claim(db, fresh, deal.a, deal.admin)
    assert not await read_grant(db, deal.a)


@pytest.mark.asyncio
async def test_downgrade_does_not_rebill_used_included_minutes_as_topups(deal):
    db = deal.conn
    await _bind(deal)
    await apply_change(db, _event("upgrade", 3, 2, old="one", ref="two"))
    await db.execute("UPDATE tenants SET allowance_anchor_at=now()-interval '1 day' WHERE id=$1", deal.a)
    await db.execute("INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',7)", deal.a)
    campaign = await db.fetchval("INSERT INTO campaigns(tenant_id,name) VALUES($1,'Usage') RETURNING id", deal.a)
    await db.execute(
        """INSERT INTO calls(tenant_id,campaign_id,phone_number,duration_seconds,status,created_at)
           VALUES ($1,$2,'000',960,'completed',now()-interval '1 hour')""", deal.a, campaign)
    assert (await compute_minutes_status(db, str(deal.a))).remaining_minutes == 11
    await apply_change(db, _event("downgrade", 4, 1, old="two", ref="three"))
    assert (await compute_minutes_status(db, str(deal.a))).remaining_minutes == 7
    await apply_change(db, _event("upgrade", 5, 2, old="three", ref="four"))
    assert (await compute_minutes_status(db, str(deal.a))).remaining_minutes == 11


async def _refused(db, error, sql, *args):
    with pytest.raises(asyncpg.CheckViolationError, match=error):
        async with db.transaction():
            await db.execute(sql, *args)


@pytest.mark.asyncio
async def test_enforce_seats_campaigns_and_deployed_agent_limits_and_leave_nonbuyers_alone(deal):
    db = deal.conn
    await _bind(deal)
    extra = uuid4()
    await db.execute("INSERT INTO user_profiles(id,email,tenant_id) VALUES ($1,$2,$3)",
                     extra, f"{extra}@example.invalid", deal.a)
    await _refused(db, "deal_users",
                   """INSERT INTO tenant_users(user_id,tenant_id,role_id)
                      SELECT $1,$2,id FROM roles WHERE name='user'""", extra, deal.a)
    create = "INSERT INTO campaigns(tenant_id,name,status) VALUES($1,'Synthetic',$2) RETURNING id"
    first = await db.fetchval(create, deal.a, 'running')
    other = await db.fetchval(create, deal.a, 'draft')
    await _refused(db, "deal_agents", "UPDATE campaigns SET status='running' WHERE id=$1", other)
    await _refused(db, "deal_campaigns", create, deal.a, 'draft')
    await db.execute("UPDATE campaigns SET status='paused' WHERE id=$1", first)
    await db.execute("UPDATE campaigns SET status='running' WHERE id=$1", other)
    for _ in range(3):
        await db.fetchval(create, deal.b, 'running')


@pytest.mark.asyncio
async def test_refund_stops_queued_and_new_calls_but_does_not_lock_login(deal):
    from app.domain.services.telephony.call_authority import (
        read_call_authority,
        read_formal_account_authority,
    )

    db = deal.conn
    await _bind(deal)
    campaign = await db.fetchval(
        "INSERT INTO campaigns(tenant_id,name,status) VALUES($1,'Sample','running') RETURNING id", deal.a)
    lead = await db.fetchval(
        "INSERT INTO leads(tenant_id,campaign_id,phone_number) VALUES($1,$2,'000') RETURNING id", deal.a, campaign)
    await db.execute(
        "INSERT INTO dialer_jobs(tenant_id,campaign_id,lead_id,phone_number) VALUES ($1,$2,$3,'000')",
        deal.a, campaign, lead)
    assert (await read_call_authority(db, deal.a)).allowed
    await apply_change(db, _event("deactivate", 4))
    assert await db.fetchval("SELECT status FROM dialer_jobs WHERE tenant_id=$1", deal.a) == 'blocked'
    assert (await read_formal_account_authority(db, deal.a)).allowed
    assert (await read_call_authority(db, deal.a)).reason == 'license_revoked'
    await _refused(db, "license_revoked",
                   "INSERT INTO calls(tenant_id,campaign_id,phone_number) VALUES($1,$2,'000')", deal.a, campaign)


@pytest.mark.asyncio
async def test_deal_call_limit_checks_both_directions_and_releases_on_terminal(deal):
    db = deal.conn
    await _bind(deal)
    new = "INSERT INTO campaigns(tenant_id,name,direction) VALUES($1,'Calls',$2) RETURNING id"
    outgoing = await db.fetchval(new, deal.a, "outbound")
    incoming = await db.fetchval(new, deal.a, "inbound")
    ordinary = await db.fetchval(new, deal.b, "outbound")
    create = "INSERT INTO calls(tenant_id,phone_number,direction,campaign_id) VALUES ($1,'000',$2,$3) RETURNING id"
    cid = await db.fetchval(create, deal.a, 'outbound', outgoing)
    await _refused(db, "deal_concurrency", create, deal.a, 'inbound', incoming)
    await db.execute("UPDATE calls SET status='failed',duration_seconds=0 WHERE id=$1", cid)
    await db.fetchval(create, deal.a, 'outbound', outgoing)
    await db.fetchval(create, deal.b, 'outbound', ordinary)


@pytest.mark.asyncio
async def test_confirmed_identity_cannot_be_substituted_by_a_second_buyer(deal):
    db = deal.conn
    first = await _prepare(deal)
    second = await issue_ticket(db, fingerprint("one"), "different owner", 1, issued_at=100)
    with pytest.raises(DealError, match="tier_mismatch"):
        await issue_ticket(db, fingerprint("one"), "synthetic owner", 2, issued_at=100)
    assert await claim(db, first, deal.a, deal.admin) == "bound"
    with pytest.raises(DealError, match="already_bound"):
        await claim(db, second, deal.a, deal.admin)
    with pytest.raises(DealError, match="already_bound"):
        await issue_ticket(db, fingerprint("one"), "different owner", 1, issued_at=100)


@pytest.mark.asyncio
async def test_capacity_is_checked_before_grant_without_deleting_any_data(deal):
    db = deal.conn
    ticket = await _prepare(deal)
    await db.execute(
        """INSERT INTO campaigns(tenant_id,name,status)
           SELECT $1,'Campaign '||g,'running' FROM generate_series(1,3) g""", deal.a)
    with pytest.raises(DealError, match="deal_campaigns"):
        await claim(db, ticket, deal.a, deal.admin)
    assert await db.fetchval("SELECT COUNT(*) FROM campaigns WHERE tenant_id=$1", deal.a) == 3
    assert await read_grant(db, deal.a) is None
    await db.execute("UPDATE campaigns SET status='deleted' WHERE tenant_id=$1 AND name='Campaign 3'", deal.a)
    with pytest.raises(DealError, match="deal_agents"):
        await claim(db, ticket, deal.a, deal.admin)
    await db.execute("UPDATE campaigns SET status='paused' WHERE tenant_id=$1 AND name='Campaign 2'", deal.a)
    assert await claim(db, ticket, deal.a, deal.admin) == "bound"


@pytest.mark.asyncio
async def test_refunded_workspaces_need_explicit_admin_consent_to_resume_prepaid_calls(deal):
    from app.domain.services.appsumo.licenses import resume_prepaid
    from app.domain.services.payg import PurchaseRefused, tenant_purchase_audience
    from app.domain.services.telephony.call_authority import read_call_authority

    db = deal.conn
    await _bind(deal)
    assert await tenant_purchase_audience(db, str(deal.a)) == "payg"
    await db.execute("INSERT INTO billing_ledger(tenant_id,kind,minutes_delta) VALUES($1,'topup',7)", deal.a)
    await apply_change(db, _event("deactivate", 3))
    with pytest.raises(PurchaseRefused):
        await tenant_purchase_audience(db, str(deal.a))
    with pytest.raises(DealError, match="owner_required"):
        await resume_prepaid(db, deal.a, deal.member)
    assert not (await read_call_authority(db, deal.a)).allowed
    assert await resume_prepaid(db, deal.a, deal.admin) == "resumed"
    assert await resume_prepaid(db, deal.a, deal.admin) == "unchanged"
    assert (await read_call_authority(db, deal.a)).allowed
    assert await db.fetchval("SELECT plan_id FROM tenants WHERE id=$1", deal.a) == "payg"
    assert await db.fetchval("SELECT count(*) FROM appsumo_events WHERE event_kind='resume'") == 1
    assert (await compute_minutes_status(db, str(deal.a))).remaining_minutes == 7
    assert await read_grant(db, deal.a) is None


@pytest.mark.asyncio
async def test_topup_restriction_and_tied_lifetime_key_changes(deal):
    from app.domain.services.payg import PurchaseRefused, tenant_purchase_audience

    db = deal.conn
    await _bind(deal)
    await publish(db, [_tier(3, allow_topups=False)])
    upgrade = _event("upgrade", 2, 3, old="one", ref="three")
    assert await apply_change(db, upgrade) == "applied"
    assert await apply_change(db, upgrade) == "duplicate"
    with pytest.raises(PurchaseRefused) as refused:
        await tenant_purchase_audience(db, str(deal.a))
    assert refused.value.code == "topups_unavailable"
    assert await apply_change(db, _event("deactivate", 2, 3, ref="three")) == "applied"
    assert await apply_change(db, _event("activate", 2, 3, ref="three")) == "stale"
    assert await read_grant(db, deal.a) is None


@pytest.mark.asyncio
async def test_both_checkout_claims_stop_before_provider_contact(deal, monkeypatch):
    from contextlib import asynccontextmanager
    from app.domain.services import billing_checkout as card, paypal_subscriptions as paypal

    @asynccontextmanager
    async def scoped(_pool, tenant_id):
        assert str(tenant_id) == str(deal.a)
        async with deal.conn.transaction():
            yield deal.conn

    await _bind(deal)
    monkeypatch.setattr(card, "acquire_with_tenant", scoped)
    monkeypatch.setattr(paypal, "acquire_with_tenant", scoped)
    monkeypatch.setattr(card, "billing_return_urls", lambda _: ("success", "failure"))
    option_id = str(uuid4())
    for action in (
        lambda: card.CheckoutAttempts(None, None)._claim(str(deal.a), str(uuid4()), {"id": option_id}, "", ""),
        lambda: paypal.PayPalSubscriptionService(None)._claim(str(deal.a), str(uuid4()), option_id, {}, {}, "test"),
    ):
        with pytest.raises(card.CheckoutError) as refusal:
            await action()
        assert refusal.value.request_not_started and refusal.value.code == "subscription_exists"
    for table in ("billing_checkout_attempts", "paypal_subscriptions"):
        assert not await deal.conn.fetchval(f"SELECT count(*) FROM {table} WHERE tenant_id=$1", deal.a)


@pytest.mark.asyncio
async def test_marketplace_operations_are_denied_even_to_a_tenant_with_table_grants(deal):
    db = deal.conn
    await _bind(deal)
    await db.execute("SET LOCAL app.bypass_rls='off'")
    await db.execute("SELECT set_config('app.current_tenant_id',$1,true)", str(deal.a))
    assert await read_grant(db, deal.a)
    assert await db.fetchval("SELECT count(*) FROM public.appsumo_read_terms('sample-2')") == 0
    assert not await db.fetchval(
        """SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
            WHERE n.nspname='public' AND p.proname LIKE 'appsumo_%' AND p.prosecdef)""")
    for query, params in (
        ("SELECT public.appsumo_license_count()", ()),
        ("SELECT public.appsumo_seen($1)", (fingerprint("one"),)),
        ("SELECT * FROM public.appsumo_history($1,25,0)", (deal.a,)),
        ("SELECT * FROM public.appsumo_lock_reference($1)", (fingerprint("one"),)),
        ("SELECT public.appsumo_begin_signin($1,$2)", (fingerprint("state"), fingerprint("browser"))),
        ("SELECT public.appsumo_take_claim($1)", (fingerprint("pending"),)),
        ("SELECT public.appsumo_record_signout($1,$2,$3)", (fingerprint("buyer"), fingerprint("signout"), 1)),
        ("SELECT * FROM public.appsumo_compare($1)", ([fingerprint("one")],)),
    ):
        with pytest.raises(asyncpg.InsufficientPrivilegeError, match="service_context_required"):
            async with db.transaction():
                await db.fetch(query, *params)


@pytest.mark.asyncio
@pytest.mark.parametrize("when", ["before_activation", "before_dial", "after_dial"])
async def test_browser_rehearsal_never_occupies_a_phone_slot_and_still_respects_refund(deal, when):
    import time
    from contextlib import asynccontextmanager

    from app.api.v1.endpoints.campaign_test_ws import (
        _finalise_test_call, _record_test_call, _tenant_test_refusal,
    )
    from app.domain.models.voice_contract import generate_talklee_call_id
    from app.domain.services.minutes_quota import outbound_remaining_seconds

    @asynccontextmanager
    async def lease():
        yield deal.conn

    pool = SimpleNamespace(acquire=lease)
    app = SimpleNamespace(db_pool=pool)
    voice = SimpleNamespace(call_id=str(uuid4()), talklee_call_id=generate_talklee_call_id())
    example = (await outbound_campaigns(deal))[deal.a]

    async def rehearse():
        assert await _tenant_test_refusal(pool, deal.a) is None
        result = await _record_test_call(app, deal.a, example, voice, SimpleNamespace())
        assert result == voice.call_id

    if when == "before_activation":
        await rehearse()
    assert await _bind(deal) == "bound"
    if when == "before_dial":
        await rehearse()
    dial = """INSERT INTO calls(tenant_id,campaign_id,phone_number,direction,status)
              VALUES ($1,$2,'000','outbound','in_progress') RETURNING id"""
    phone = await deal.conn.fetchval(dial, deal.a, example)
    if when == "after_dial":
        await rehearse()
    await _refused(deal.conn, "deal_concurrency", dial, deal.a, example)
    await _finalise_test_call(app, deal.a, voice.call_id, time.time() - 111)
    recorded = await deal.conn.fetchrow(
        "SELECT is_test,duration_seconds,status FROM calls WHERE id=$1", voice.call_id)
    assert recorded["is_test"] and recorded["duration_seconds"] >= 110 and recorded["status"] == "completed"
    assert (await compute_minutes_status(deal.conn, str(deal.a))).used_minutes == 0
    await _refused(deal.conn, "deal_concurrency", dial, deal.a, example)
    await deal.conn.execute("UPDATE calls SET status='completed',duration_seconds=45,ended_at=now() WHERE id=$1", phone)
    # The display counts completed minutes. The phone cutoff uses exact seconds.
    assert await outbound_remaining_seconds(deal.conn, str(deal.a)) == 600 - 45
    next_phone = await deal.conn.fetchval(dial, deal.a, example)
    await deal.conn.execute(
        "UPDATE calls SET status='completed',duration_seconds=15,ended_at=now() WHERE id=$1", next_phone)
    assert await outbound_remaining_seconds(deal.conn, str(deal.a)) == 540
    assert (await compute_minutes_status(deal.conn, str(deal.a))).used_minutes == 1
    await apply_change(deal.conn, _event("deactivate", 3))
    assert await _tenant_test_refusal(pool, deal.a) == "license_revoked"


@pytest.mark.asyncio
async def test_licenses_in_use_raise_an_alert_while_the_connection_is_off(deal, monkeypatch):
    from contextlib import asynccontextmanager

    from scripts import healthwatch_appsumo as watch

    @asynccontextmanager
    async def lease(pool, tenant_id, **_):
        assert pool == "pool" and tenant_id is None
        yield deal.conn

    monkeypatch.setattr(watch, "acquire_with_tenant", lease)
    monkeypatch.setenv("APPSUMO_ENABLED", "")
    assert await watch.check_appsumo_deliveries(None, "pool") == {}
    await _bind(deal)
    assert await watch.check_appsumo_deliveries(None, "pool") == {"appsumo_events": {
        "status": "alert", "failed": 0, "signature_refused": False, "settings_missing": False, "switched_off": True}}
    assert await apply_change(deal.conn, _event("deactivate", 5)) == "applied"
    assert await watch.check_appsumo_deliveries(None, "pool") == {}
