"""Only approved monitoring limits activate read-only cost and usage alerts."""
import json
from contextlib import asynccontextmanager
from decimal import Decimal

import pytest

from app.core.operational_alerts import _sentences
from scripts import healthwatch as watch
from scripts import healthwatch_calls as monitor


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for fields in monitor._SETTINGS.values():
        for field in fields:
            monkeypatch.delenv("TALKY_MONITOR_" + field, raising=False)


def _set(monkeypatch, **values):
    for key, value in values.items():
        monkeypatch.setenv("TALKY_MONITOR_" + key, value)


def _activate(monkeypatch):
    _set(monkeypatch,
         CALL_FAILURE_PERCENT="25", MIN_FINISHED_CALLS="4", CALL_MINUTES_24H="1",
         COST_USD_24H="0.05", COST_USD_PER_MINUTE="0.05")


def _sample(**values):
    return dict(dict(sampled=5, finished=4, failed=1, seconds=60, missing_duration=0), **values)


def _all(monkeypatch, **values):
    _activate(monkeypatch)
    return monitor._evaluate(_sample(**values), monitor._limits()[1])


async def test_absent_and_invalid_settings_skip_database(monkeypatch):
    @asynccontextmanager
    async def never(*args, **kwargs):
        pytest.fail("Unexpected query")
        yield

    monkeypatch.setattr(monitor, "acquire_with_tenant", never)
    assert await watch.check_call_budgets(None) == {}
    _set(monkeypatch,
         CALL_FAILURE_PERCENT="100", COST_USD_24H="1", CALL_MINUTES_24H="0")
    assert await watch.check_call_budgets(None) == {k: {"status": "unconfigured"} for k in monitor._SETTINGS}
    _set(monkeypatch,
         CALL_FAILURE_PERCENT="101", MIN_FINISHED_CALLS="50", COST_USD_PER_MINUTE="0.0000000001")
    assert await watch.check_call_budgets(None) == {k: {"status": "unconfigured"} for k in monitor._SETTINGS}


@pytest.mark.parametrize("value", ["0", "001", "1e-1", "", "-0.1", "0.00", "NaN", "0.1\n", "4,56"])
async def test_invalid_budget_does_not_disable_other_checks(monkeypatch, value):
    _activate(monkeypatch)
    _set(monkeypatch, COST_USD_24H=value)
    result = await monitor.check_call_budgets(None)
    assert result["estimated_spend"]["status"] == "unconfigured"
    assert result["session_failures"]["status"] == result["call_usage"]["status"] == "unavailable"


def test_boundaries_are_inclusive_and_ignore_in_progress_denominator(monkeypatch):
    exact = _all(monkeypatch)
    assert all(row["status"] == "alert" for row in exact.values())
    assert exact["estimated_spend"]["estimated_variable_usd"] == "0.050000000"
    for name, result in exact.items():
        fingerprint = watch.fingerprint(name, result)
        assert fingerprint == name + ":alert"
        assert name not in _sentences(fingerprint)[0]
    below = _all(monkeypatch, failed=0, seconds=59)
    assert all(row["status"] == "ok" for row in below.values())
    few = _all(monkeypatch, finished=3, failed=3)
    assert few["session_failures"]["status"] == "insufficient_sample"
    assert few["estimated_spend"]["status"] == "alert"


def test_budget_does_not_round_before_comparison_and_handles_missing_duration(monkeypatch):
    limits = {"estimated_spend": [Decimal("0.000000001"), Decimal("0.000000001")]}
    below = monitor._evaluate(_sample(seconds=59), limits)
    assert below["estimated_spend"]["status"] == "ok"
    partial = _all(monkeypatch, seconds=59, missing_duration=1)
    assert partial["session_failures"]["status"] == "alert"
    assert partial["estimated_spend"]["status"] == partial["call_usage"]["status"] == "unavailable"
    exceeded = _all(monkeypatch, seconds=65, missing_duration=1)
    assert exceeded["estimated_spend"]["status"] == exceeded["call_usage"]["status"] == "alert"


@pytest.mark.parametrize("changes", [
    {"sampled": monitor._MAX_ROWS + 1}, {"failed": 5}, {"seconds": -1}, {"finished": True},
    {"seconds": 10.5}, {"missing_duration": 5}, {"finished": None}, {"sampled": 0},
])
async def test_unconfirmed_totals_never_look_healthy(monkeypatch, changes):
    _activate(monkeypatch)

    class Connection:
        async def fetchrow(self, sql, cap, statuses):
            assert "LIMIT $1" in sql and cap == monitor._MAX_ROWS + 1 and "failed" in statuses
            return _sample(**changes, phone_number="private")

    @asynccontextmanager
    async def acquire(pool, tenant, *, timeout):
        assert tenant is None and timeout == 1
        yield Connection()

    monkeypatch.setattr(monitor, "acquire_with_tenant", acquire)
    result = await monitor.check_call_budgets(object())
    assert all(row["status"] == "unavailable" for row in result.values())
    assert "private" not in json.dumps(result)
