"""Admission monitoring must use terminal counts, never the last status alone."""
import hashlib
import json
import time
from dataclasses import replace
from uuid import uuid4

import fakeredis.aioredis
import pytest

from app.infrastructure.metrics import provider_observations as observed
from app.infrastructure.metrics import provider_attempt_totals as counts
from scripts import healthwatch as watch


def _item(stamp, component="llm"):
    tenant, revision = str(uuid4()), uuid4().hex
    scope = json.dumps([component, "sample", "platform", tenant, None, revision], separators=(",", ":"))
    return observed.ProviderObservation(
        reference=hashlib.sha256(scope.encode()).hexdigest()[:32], component=component, provider="sample",
        credential_revision=revision, credential_source="platform", credential_id=None,
        tenant_id=tenant, observed_at_us=stamp, outcome="completed", error_category="none",
        first_output_ms=12, elapsed_ms=39, output_seen=True, protocol_accepted=True,
    )


@pytest.fixture
async def cache(monkeypatch):
    monkeypatch.delenv("TALKY_MONITOR_PROVIDER_MAX_FAILURE_PERCENT", raising=False)
    monkeypatch.delenv("TALKY_MONITOR_PROVIDER_MIN_ATTEMPTS", raising=False)
    async with fakeredis.aioredis.FakeRedis() as client:
        yield client


async def test_same_scope_has_a_denominator_even_after_latest_outcome_changed(cache):
    stamp = time.time_ns() // 1000 - 12_000
    sample = _item(stamp)
    failure = replace(sample, outcome="failed", error_category="transport")
    await observed._write_observation(cache, failure)
    await observed._write_observation(cache, failure)
    for i, outcome in enumerate(("incomplete", "cancelled", "completed", "completed"), 1):
        await observed._write_observation(cache, replace(sample, observed_at_us=stamp+i, outcome=outcome))
    report = await watch.check_provider_observations(cache)
    rate = report["provider_error_rate"]
    assert report["provider_observations"]["failed_last_observations"] == 0
    assert rate["status"] == "observed" and rate["scope"] == "recorded_terminal_attempts"
    assert rate["failed"] == 1 and rate["decided"] == 3 and rate["failure_percent"] == 33.33
    assert rate["incomplete"] == 1 and rate["cancelled"] == 1 and rate["connected"] == 0
    assert rate["components"]["llm"]["decided"] == 3
    assert "provider_failure_limit" not in report
    for private in (sample.reference, sample.tenant_id, sample.credential_revision, sample.provider):
        assert private not in json.dumps(report)
    bucket = counts.bucket(stamp)
    assert 0 < await cache.ttl(bucket) <= observed.TTL_SECONDS + 60
    assert set(await cache.hkeys(bucket)) == {b"llm:completed", b"llm:failed", b"llm:incomplete", b"llm:cancelled"}


async def test_windows_reject_stale_counts_and_never_treat_cancel_or_connection_as_success(cache):
    now = time.time_ns() // 1000
    sample = _item(now)
    await observed._write_observation(cache, replace(_item(now, "realtime"), outcome="connected"))
    await observed._write_observation(cache, replace(sample, outcome="cancelled", observed_at_us=now+1))
    result = await counts.read_rate(cache, now_us=now)
    assert result["status"] == "unavailable" and result["decided"] == 0
    assert result["connected"] == result["cancelled"] == 1 and "failure_percent" not in result
    await observed._write_observation(cache, replace(sample, observed_at_us=now+2))
    assert (await counts.read_rate(cache, now_us=now))["decided"] == 1
    expired = await counts.read_rate(cache, now_us=now+600_000_000)
    assert expired["status"] == "unavailable" and expired["decided"] == 0


@pytest.mark.parametrize("field,value", [
    ("llm:failed", "-4"), ("llm:connection_lost", "1"), ("bad:failed", "2"),
    ("llm:completed", "NaN"), ("llm:failed", "999999999999999999999"),
])
async def test_invalid_counter_makes_rate_unavailable(cache, field, value):
    now = time.time_ns() // 1000
    await observed._write_observation(cache, _item(now))
    await cache.hset(counts.bucket(now), field, value)
    result = await counts.read_rate(cache, now_us=now)
    assert result["status"] == "unavailable" and "failure_percent" not in result
    assert "no_request_denominator" in result["reason"]


async def test_failure_threshold_uses_each_component_and_real_unrounded_fraction(cache, monkeypatch):
    stamp = time.time_ns() // 1000
    sample = _item(stamp)
    monkeypatch.setenv("TALKY_MONITOR_PROVIDER_MAX_FAILURE_PERCENT", "33")
    assert (await watch.check_provider_observations(cache))["provider_failure_limit"]["status"] == "unconfigured"
    monkeypatch.setenv("TALKY_MONITOR_PROVIDER_MIN_ATTEMPTS", "3")
    await observed._write_observation(cache, replace(sample, outcome="failed", error_category="provider"))
    await observed._write_observation(cache, replace(sample, observed_at_us=stamp+1))
    assert (await watch.check_provider_observations(cache))["provider_failure_limit"]["status"] == "insufficient_sample"
    for i in range(2, 7):
        await observed._write_observation(cache, _item(stamp+i, "tts"))
    await observed._write_observation(cache, replace(sample, observed_at_us=stamp+7))
    exceeded = (await watch.check_provider_observations(cache))["provider_failure_limit"]
    assert exceeded["status"] == "alert" and exceeded["components"] == ["llm"]
    await watch._record_failing_checks(cache, {"provider_failure_limit": exceeded})
    assert b"provider_failure_limit:alert" in await cache.get(watch.FAILING_KEY + watch.host_suffix())
    await observed._write_observation(cache, replace(sample, observed_at_us=stamp+8))
    recovered = (await watch.check_provider_observations(cache))["provider_failure_limit"]
    assert recovered["status"] == "ok"
    await watch._record_failing_checks(cache, {"provider_failure_limit": recovered})
    assert await cache.get(watch.FAILING_KEY + watch.host_suffix()) is None
