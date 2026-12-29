"""Aggregate actual database states from two disposable workspaces without exposing either."""
import json
from contextlib import asynccontextmanager

import pytest

from scripts import healthwatch_calls as monitor
from tests.integration.test_appsumo_pg import outbound_campaigns, workspace_fixture as workspace_fixture

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
async def test_terminal_non_test_usage_over_24_hours_is_bounded_and_read_only(deal, monkeypatch):
    db = deal.conn
    monkeypatch.setenv("TALKY_MONITOR_CALL_FAILURE_PERCENT", "50")
    monkeypatch.setenv("TALKY_MONITOR_MIN_FINISHED_CALLS", "2")
    monkeypatch.setenv("TALKY_MONITOR_CALL_MINUTES_24H", "2")
    monkeypatch.setenv("TALKY_MONITOR_COST_USD_24H", "0.125001")
    monkeypatch.setenv("TALKY_MONITOR_COST_USD_PER_MINUTE", "0.0625")

    @asynccontextmanager
    async def acquire(pool, tenant_id, **kwargs):
        assert tenant_id is None and pool is db
        yield db

    monkeypatch.setattr(monitor, "acquire_with_tenant", acquire)
    baseline = await monitor.check_call_budgets(db)
    assert baseline["session_failures"]["finished"] == 0
    campaigns = await outbound_campaigns(deal)
    await db.execute(
        """INSERT INTO calls(tenant_id,campaign_id,status,phone_number,is_test,duration_seconds,created_at) VALUES
           ($1,$3,'completed','private',false,120,now()-interval '24 hours'),
           ($2,$4,'failed','private',false,0,now()),
           ($1,$3,'completed','private',true,67,now()),
           ($1,$3,'completed','private',false,76,now()-interval '25 hours'),
           ($2,$4,'initiated','private',false,100,now()),
           ($2,$4,'completed','private',false,23,now()+interval '1 hour')""", deal.a, deal.b, campaigns[deal.a], campaigns[deal.b])
    result = await monitor.check_call_budgets(db)
    assert result["session_failures"]["finished"] == 2 and result["session_failures"]["failed"] == 1
    assert result["session_failures"]["status"] == result["call_usage"]["status"] == "alert"
    assert result["estimated_spend"]["status"] == "ok"
    assert result["estimated_spend"]["estimated_variable_usd"] == "0.125000000"
    for item in (str(deal.a), str(deal.b), "private"):
        assert item not in json.dumps(result)
    await db.execute("INSERT INTO calls(tenant_id,campaign_id,status,phone_number) VALUES ($1,$2,'ended','example')",
                     deal.a, campaigns[deal.a])
    result = await monitor.check_call_budgets(db)
    assert result["session_failures"]["status"] == "ok"
    assert result["estimated_spend"]["status"] == "unavailable"
    assert result["call_usage"]["status"] == "alert"
