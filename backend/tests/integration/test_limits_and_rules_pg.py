"""Call limits and fraud rules through CallGuard.evaluate on real rows (PostgreSQL).

The guard runs as a restricted database role, so row level security is enforced.
"""
from types import SimpleNamespace
from uuid import uuid4

import pytest
import pytest_asyncio

from app.api.v1.endpoints import abuse_monitoring as api
from app.domain.services import abuse_observer
from app.domain.services.abuse_rules import drain_event_writes
from app.domain.services.call_guard import CallGuard, CheckResult, GuardCheck, GuardDecision
from tests.helpers.support_db import support_db  # noqa: F401 - restricted database role

pytestmark = pytest.mark.integration

GB = "+442079460100"


def gb(n: int) -> str:
    return f"+44207946{n:04d}"


@pytest_asyncio.fixture
async def world(support_db):  # noqa: F811
    db = support_db
    db.a, db.b = db.tenants["a"], db.tenants["b"]
    abuse_observer._dedup_local.clear()
    # The migrations ship global rules; each test writes exactly the ones it needs.
    shipped = [r["id"] for r in await db.owner.fetch(
        "UPDATE abuse_detection_rules SET is_active = FALSE "
        "WHERE tenant_id IS NULL AND is_active RETURNING id")]
    db.campaigns, db.partners, db.rules = {}, [], []
    for tenant in (db.a, db.b):
        db.campaigns[tenant] = await db.owner.fetchval(
            "INSERT INTO campaigns(tenant_id, name) VALUES($1, 'Limits test') RETURNING id", tenant)
    db.guard = CallGuard(db_pool=db.pool, redis_client=None)

    # Minute allowances are not under test, and these workspaces have bought none.
    async def enough_minutes(**_):
        return CheckResult(check=GuardCheck.MINUTES_QUOTA, passed=True)

    db.guard._check_minutes_quota = enough_minutes
    try:
        yield db
    finally:
        await drain_event_writes()
        tenants = [db.a, db.b]
        await db.owner.execute("DELETE FROM abuse_detection_rules WHERE id = ANY($1::uuid[])", db.rules)
        await db.owner.execute("UPDATE abuse_detection_rules SET is_active = TRUE WHERE id = ANY($1::uuid[])",
                               shipped)
        for table in ("abuse_events", "call_guard_decisions", "tenant_call_limits", "calls", "campaigns"):
            await db.owner.execute(f"DELETE FROM {table} WHERE tenant_id = ANY($1::uuid[])", tenants)
        await db.owner.execute("UPDATE tenants SET white_label_partner_id = NULL WHERE id = ANY($1::uuid[])", tenants)
        for record, workspace in db.partners:
            await db.owner.execute("DELETE FROM partner_limits WHERE partner_id = $1", workspace)
            await db.owner.execute("DELETE FROM white_label_partners WHERE id = $1", record)
            await db.owner.execute("DELETE FROM call_guard_decisions WHERE partner_id = $1", workspace)
            await db.owner.execute("DELETE FROM tenants WHERE id = $1", workspace)


async def call(db, tenant=None, number=GB, *, ago=30, direction="outbound", test=False,
               status="completed", duration=60):
    tenant = tenant or db.a
    return await db.owner.fetchval(
        """INSERT INTO calls(tenant_id, campaign_id, phone_number, direction, is_test, status,
                             duration_seconds, talklee_call_id, created_at)
           VALUES($1, $2, $3, $4, $5, $6, $7, $8, now() - make_interval(secs => $9)) RETURNING id""",
        tenant, db.campaigns[tenant] if direction == "outbound" else None, number, direction, test,
        status, duration, "tlk_" + uuid4().hex[:12], ago)


async def limits(db, tenant=None, *, minute=60, hour=1000, day=10000):
    await db.owner.execute(
        "INSERT INTO tenant_call_limits(tenant_id, calls_per_minute, calls_per_hour, calls_per_day) "
        "VALUES($1, $2, $3, $4)", tenant or db.a, minute, hour, day)


async def rule(db, rule_type, *, tenant="a", action="block", warn=None, block=None, window=60,
               parameters=None, priority=100):
    tenant_id = {"a": db.a, "b": db.b, None: None}[tenant]
    rule_id = await db.owner.fetchval(
        """INSERT INTO abuse_detection_rules(tenant_id, rule_name, rule_type, parameters, warn_threshold,
               block_threshold, action_on_trigger, analysis_window_minutes, priority)
           VALUES($1, $2, $3, $4::text::jsonb, $5, $6, $7, $8, $9) RETURNING id""",
        tenant_id, f"test {rule_type}", rule_type, parameters or "{}", warn, block, action, window, priority)
    db.rules.append(rule_id)
    return rule_id


async def judge(db, number=GB, *, tenant=None, call_id=None):
    result = await db.guard.evaluate(
        tenant_id=str(tenant or db.a), phone_number=number, call_type="outbound",
        call_id=str(call_id) if call_id else None)
    await drain_event_writes()
    return result


def failed(result):
    return [(c.check, c.reason) for c in result.check_results if not c.passed]


async def events(db, tenant=None):
    return await db.owner.fetch(
        "SELECT * FROM abuse_events WHERE tenant_id = $1 ORDER BY created_at", tenant or db.a)


async def test_no_limits_and_no_rules_allows(world):
    result = await judge(world)
    assert result.decision == GuardDecision.ALLOW, failed(result)
    assert await events(world) == []


async def test_the_call_over_the_minute_limit_waits_until_the_oldest_leaves(world):
    await limits(world, minute=2)
    await call(world, ago=40)
    assert (await judge(world)).decision == GuardDecision.ALLOW
    await call(world, ago=10)
    result = await judge(world)
    assert result.decision == GuardDecision.THROTTLE
    assert failed(result) == [(GuardCheck.RATE_LIMIT, "calls_per_minute: 2/2")]
    assert 18 <= result.retry_after_seconds <= 20


async def test_the_longest_wait_is_reported(world):
    await limits(world, minute=1, day=2)
    await call(world, ago=7200)
    await call(world, ago=5)
    result = await judge(world)
    assert failed(result) == [(GuardCheck.RATE_LIMIT, "calls_per_day: 2/2")]
    assert 79100 <= result.retry_after_seconds <= 79200


async def test_the_standard_limits_apply_with_nothing_saved(world):
    for _ in range(60):
        await call(world, ago=20)
    assert failed(await judge(world)) == [(GuardCheck.RATE_LIMIT, "calls_per_minute: 60/60")]


async def test_the_judged_call_tests_inbound_and_other_workspaces_do_not_count(world):
    await limits(world, hour=1)
    await rule(world, "velocity_spike", block=1)
    mine = await call(world, ago=5, status="initiated")
    await call(world, ago=5, test=True)
    await call(world, ago=5, direction="inbound")
    await call(world, world.b, ago=5)
    await rule(world, "repeat_number", tenant="b", block=1)
    for call_id in (mine, await world.owner.fetchval("SELECT talklee_call_id FROM calls WHERE id = $1", mine)):
        result = await judge(world, call_id=call_id)
        assert result.decision == GuardDecision.ALLOW, failed(result)
    # The same row counts for any other call.
    assert (await judge(world)).decision == GuardDecision.THROTTLE


async def test_partner_totals_follow_the_white_label_link(world):
    db = world
    workspace = await db.owner.fetchval(
        "INSERT INTO tenants(business_name, subscription_status) VALUES('Limits partner', 'active') RETURNING id")
    record = await db.owner.fetchval(
        "INSERT INTO white_label_partners(tenant_id, company_name) VALUES($1, 'Limits partner') RETURNING id",
        workspace)
    db.partners.append((record, workspace))
    await db.owner.execute("UPDATE tenants SET white_label_partner_id = $1 WHERE id = ANY($2::uuid[])",
                           record, [db.a, db.b])
    await db.owner.execute(
        "INSERT INTO partner_limits(partner_id, aggregate_calls_per_hour, aggregate_concurrent_calls) "
        "VALUES($1, 2, 1)", workspace)
    await call(db, db.b, ago=100)
    assert (await judge(db)).decision == GuardDecision.ALLOW
    await call(db, db.a, ago=50)
    result = await judge(db)
    assert result.decision == GuardDecision.THROTTLE
    assert failed(result) == [(GuardCheck.RATE_LIMIT, "partner_calls_per_hour: 2/2")]
    assert 3495 <= result.retry_after_seconds <= 3500

    # A running call of another workspace of the partner.
    await db.owner.execute("UPDATE partner_limits SET aggregate_calls_per_hour = 100 WHERE partner_id = $1", workspace)
    busy = await call(db, db.b, ago=5, status="in_call")
    await db.owner.execute(
        "INSERT INTO tenant_telephony_concurrency_leases(tenant_id, call_id, talklee_call_id, lease_kind) "
        "VALUES($1, $2, 'tlk_busy', 'call')", db.b, busy)
    try:
        result = await judge(db)
        assert failed(result) == [(GuardCheck.RATE_LIMIT, "partner_concurrent_calls: 1/1")]
        assert result.retry_after_seconds == 60
    finally:
        await db.owner.execute("DELETE FROM tenant_telephony_concurrency_leases WHERE tenant_id = $1", db.b)


# rule type, block threshold N, parameters, N - 1 matching earlier calls (and some
# that do not match), the Nth matching call, destination judged
EDGES = [
    ("velocity_spike", 2, None, [{"number": gb(1)}], {"number": gb(2)}, GB),
    ("repeat_number", 2, None, [{}, {"number": gb(1)}], {}, GB),
    ("sequential_dialing", 2, None, [{"number": gb(99)}, {"number": gb(105)}], {"number": gb(101)}, GB),
    ("toll_fraud", 2, None, [{"number": "+923001234567"}, {}], {"number": "+2348031234567"}, "+923001234999"),
    ("toll_fraud", 1, '{"countries": ["FR"]}', [{}], {"number": "+33142685300"}, "+33142685301"),
    ("international_spike", 2, None, [{}, {"number": gb(1)}], {"number": "+12125550100"}, "+33142685300"),
    ("short_duration_pattern", 2, '{"max_seconds": 8}', [{"duration": 3}, {"duration": 8}], {"duration": 7}, GB),
    ("wangiri", 2, None, [{"duration": 1}, {"duration": 5}, {"number": gb(1), "duration": 1}], {"duration": 4}, GB),
]


@pytest.mark.parametrize("rule_type,block,parameters,short,last,number", EDGES)
async def test_each_rule_type_at_its_edge(world, rule_type, block, parameters, short, last, number):
    await rule(world, rule_type, block=block, parameters=parameters)
    for row in short:
        await call(world, **row)
    result = await judge(world, number)
    assert result.decision == GuardDecision.ALLOW, failed(result)
    await call(world, **last)
    result = await judge(world, number)
    assert result.decision == GuardDecision.BLOCK
    assert failed(result) == [(GuardCheck.VELOCITY_CHECK, f"abuse_rule: {rule_type}")]


async def test_a_country_already_in_use_stays_allowed_at_the_threshold(world):
    await rule(world, "international_spike", block=2)
    await call(world)
    await call(world, number="+12125550100")
    for number in (gb(5), "+12125550101"):
        result = await judge(world, number)
        assert result.decision == GuardDecision.ALLOW, failed(result)
    assert failed(await judge(world, "+33142685300")) == [
        (GuardCheck.VELOCITY_CHECK, "abuse_rule: international_spike")]


async def test_toll_fraud_ignores_an_ordinary_destination(world):
    await rule(world, "toll_fraud", block=1)
    await call(world, number="+923001234567")
    assert (await judge(world)).decision == GuardDecision.ALLOW


async def test_calls_outside_the_window_do_not_count(world):
    await rule(world, "velocity_spike", block=1, window=10)
    await call(world, ago=660)
    assert (await judge(world)).decision == GuardDecision.ALLOW


async def test_a_throttle_rule_gives_the_real_wait(world):
    await rule(world, "velocity_spike", action="throttle", block=2, window=10)
    await call(world, ago=500)
    await call(world, ago=100)
    result = await judge(world)
    assert result.decision == GuardDecision.THROTTLE
    assert 95 <= result.retry_after_seconds <= 100


async def test_a_workspace_rule_replaces_the_global_rule_of_its_type(world):
    await rule(world, "velocity_spike", tenant=None, block=1)
    await call(world)
    assert (await judge(world)).decision == GuardDecision.BLOCK
    await rule(world, "velocity_spike", block=5)
    assert (await judge(world)).decision == GuardDecision.ALLOW


async def test_a_flag_rule_never_blocks_and_writes_one_event_per_hour(world):
    await rule(world, "velocity_spike", action="flag", block=1)
    await call(world)
    for _ in range(3):
        result = await judge(world)
        assert result.decision == GuardDecision.ALLOW, failed(result)
    row, = await events(world)
    assert (row["action_taken"], row["event_type"], row["phone_number_called"]) == ("flagged", "velocity_spike", GB)
    assert '"source": "abuse_rule"' in row["action_details"]


async def test_a_warning_then_a_block_event_that_does_not_block_by_itself(world):
    rule_id = await rule(world, "velocity_spike", warn=1, block=2)
    await call(world)
    assert (await judge(world)).decision == GuardDecision.ALLOW
    await call(world)
    assert (await judge(world, gb(5))).decision == GuardDecision.BLOCK
    assert [e["action_taken"] for e in await events(world)] == ["warned", "blocked"]
    # The rule decides again at each call: switched off, its high event blocks nothing.
    await world.owner.execute("UPDATE abuse_detection_rules SET is_active = FALSE WHERE id = $1", rule_id)
    assert (await judge(world)).decision == GuardDecision.ALLOW


async def test_a_rule_with_bad_settings_is_ignored(world):
    await rule(world, "short_duration_pattern", block=1, parameters='{"max_seconds": "ten"}')
    await rule(world, "velocity_spike", block=0)
    await rule(world, "premium_rate", block=1)
    await call(world, duration=1)
    result = await judge(world)
    assert result.decision == GuardDecision.ALLOW, failed(result)


async def test_an_old_rule_that_no_longer_passes_can_be_switched_off(world):
    rule_id = await rule(world, "after_hours", tenant=None, action="warn", warn=10)
    audit = SimpleNamespace(lock_transaction=_nothing, log_in_transaction=_nothing)
    body = dict(rule_name="old", rule_type="after_hours", action_on_trigger="warn", warn_threshold=10)
    user = SimpleNamespace(id=str(world.users["staff"]), role="platform_admin")
    with pytest.raises(api.HTTPException) as refused:
        await api.update_abuse_rule(rule_id, api.AbuseRuleSchema(**body), world.pool, user, audit)
    assert refused.value.detail == "Use calling hours in the call limits"
    saved = await api.update_abuse_rule(
        rule_id, api.AbuseRuleSchema(**body, is_active=False), world.pool, user, audit)
    assert saved.is_active is False


async def _nothing(*_args, **_kwargs):
    return None
