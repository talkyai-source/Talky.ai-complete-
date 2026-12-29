"""healthwatch `trunks`: the shared phone line alerts even when it never worked.

Every new workspace gets the shared line. The provider refused it for weeks and
the check said "ok", because only a line seen working within 7 days alerted.
A customer's own line that never worked still does not alert.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path

import fakeredis.aioredis
import pytest

from app.core import operational_alerts as alerts

BACKEND = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 30, 12, tzinfo=timezone.utc)
TENANTS = [f"{n}1111111-1111-4111-8111-111111111111" for n in (1, 2, 3)]


@pytest.fixture
def watch(monkeypatch):
    monkeypatch.setenv("PLATFORM_SIP_TRUNK_NAME", "Shared-Line")
    monkeypatch.delenv("TELEPHONY_SHARED_DEFAULT_TRUNK", raising=False)
    spec = importlib.util.spec_from_file_location("healthwatch_shared_line", BACKEND / "scripts/healthwatch.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
async def redis():
    client = fakeredis.aioredis.FakeRedis(decode_responses=True)
    yield client
    await client.aclose()


def line(tenant, *, name="shared-line", status="rejected", active=True):
    return {"id": tenant.replace("1111111-", "2222222-", 1), "tenant_id": tenant, "trunk_name": name,
            "is_active": active, "deleted_at": None, "direction": "both", "metadata": {},
            "live_registration_status": status}


async def after(watch, redis, rows, seconds):
    result = None
    for elapsed in (*range(0, seconds, 100), seconds):  # steady readings: a long gap starts the count again
        at = NOW + timedelta(seconds=elapsed)
        result = await watch.check_trunks([{**row, "live_status_checked_at": at} for row in rows], redis, now=at)
    return result


async def test_a_refused_shared_line_alerts_although_it_never_worked(watch, redis):
    result = await after(watch, redis, [line(t) for t in TENANTS], 301)
    assert result["status"] == "alert"
    assert (result["shared_line_down_count"], result["alert_count"], result["never_ready_count"]) == (3, 0, 0)


async def test_it_waits_five_minutes_like_every_other_line(watch, redis):
    result = await after(watch, redis, [line(TENANTS[0])], 200)
    assert result["status"] == "pending" and result["shared_line_down_count"] == 0


async def test_a_customers_own_line_that_never_worked_still_only_counts(watch, redis):
    result = await after(watch, redis, [line(TENANTS[0], name="Office line")], 301)
    assert result["status"] == "ok"
    assert (result["shared_line_down_count"], result["never_ready_count"]) == (0, 1)


@pytest.mark.parametrize("row", [line(TENANTS[0], status="registered"), line(TENANTS[0], active=False)])
async def test_a_working_or_switched_off_shared_line_is_ok(watch, redis, row):
    result = await after(watch, redis, [row], 301)
    assert result["status"] == "ok" and result["shared_line_down_count"] == 0


async def test_without_a_shared_line_the_name_means_nothing(watch, redis, monkeypatch):
    monkeypatch.setenv("TELEPHONY_SHARED_DEFAULT_TRUNK", "off")
    result = await after(watch, redis, [line(TENANTS[0])], 301)
    assert result["status"] == "ok" and result["never_ready_count"] == 1


async def test_a_new_workspace_is_not_a_new_failure_but_the_shared_line_is(watch, redis):
    two = await after(watch, redis, [line(t) for t in TENANTS[:2]], 301)
    three = await after(watch, redis, [line(t) for t in TENANTS], 301)
    assert watch.fingerprint("trunks", two) == watch.fingerprint("trunks", three) == "trunks:alert:0+shared"
    assert watch.fingerprint("trunks", {"status": "alert", "alert_count": 2}) == "trunks:alert:2"


@pytest.mark.parametrize("detail,sentence", [
    ("trunks:alert:0+shared", "The shared phone line is not connected: workspaces without their own line cannot call out."),
    ("trunks:alert:2+shared", "2 phone lines are not connected. The shared phone line is not connected: "
                              "workspaces without their own line cannot call out."),
    ("trunks:alert:1", "1 phone line is not connected."),
])
def test_the_alert_says_which_line(detail, sentence):
    assert alerts._DETAIL.match(detail)
    assert sentence in " ".join(alerts._sentences(detail))
