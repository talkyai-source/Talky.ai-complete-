"""Keep the monitoring signal useful through a failed local delivery and a retry."""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

import fakeredis.aioredis
import httpx
import pytest

from app.core import operational_alerts as alerts
from scripts import healthwatch
from scripts import notify_failure

UNIT = "talky-healthwatch.service"
CHECKS = ("provider_failure_limit", "call_usage", "estimated_spend", "session_failures")
LAYOUT = (
    "disk", "memory", "ntp", "units", "certificates", "redis", "workers", "email",
    "payments", "trunks", "recordings", "card_payments", "phone_owner", "app_targets",
    "layout_redis", "database_leader", "replication_lag", "app_target",
    "provider_observations", "backup_age", "address_publish", "edge_addresses",
    "sip_addresses", "redis_master", "edge_report", "restore_age",
)


@pytest.mark.parametrize("extra", [(), ("units",), LAYOUT])
def test_failed_delivery_retries_then_recovers_without_customer_fields(monkeypatch, extra):
    import asyncio

    server = fakeredis.FakeServer()
    sent = []
    transport_results = iter([503, 204, 204])
    settings = SimpleNamespace(
        talky_alert_webhook_url="https://example.invalid/local-test",
        talky_alert_email_to=None,
    )
    monkeypatch.setenv("TALKY_SERVER_ROLES", "app")
    monkeypatch.setenv("TALKY_SERVER_NAME", "app1")
    monkeypatch.setenv("TALKY_WATCH_NODES", "app1")

    async def factory():
        return fakeredis.aioredis.FakeRedis(server=server, decode_responses=True)

    async def record(failures):
        async with await factory() as client:
            await healthwatch._record_failing_checks(client, failures)
            await healthwatch._record_run(client, datetime.now(timezone.utc))
            return await alerts.healthwatch_public_state(client)

    def target(request):
        sent.append(json.loads(request.content))
        return httpx.Response(next(transport_results))

    client_type = httpx.AsyncClient
    monkeypatch.setattr(alerts, "_alert_state_client", factory)
    monkeypatch.setattr(alerts, "get_settings", lambda: settings)
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client_type(transport=httpx.MockTransport(target), **kw))
    failures = {name: {"status": "alert", "tenant_id": "private-example", "value": "123456789"}
                for name in CHECKS + extra}
    if extra == ("units",):
        failures["units"]["failed"] = [f"talky-synthetic-test-{n}.service" for n in range(30)]
    failures["provider_error_rate"] = {"status": "unavailable"}
    state = asyncio.run(record(failures))
    assert state == {"clear": False, "ran_recently": True, "failing": len(CHECKS + extra)}
    args = ["--unit", UNIT, "--send"]
    assert notify_failure.main(args) == 1
    assert notify_failure.main(args) == 0
    assert notify_failure.main(args) == 0
    assert len(sent) == 2 and sent[0] == sent[1]
    message = sent[0]["text"]
    for name in CHECKS + extra:
        assert name in message
    for term in ("private-example", "123456789", "example.invalid", "provider_error_rate"):
        assert term not in message
    for term in ("Observed provider failures", "Estimated call costs", "Recorded call time", "finished calls"):
        assert term in message

    del failures["session_failures"]
    asyncio.run(record(failures))
    assert notify_failure.main(args) == 0
    assert len(sent) == 3 and "session_failures" not in sent[-1]["text"]
    assert asyncio.run(record({})) == {"clear": True, "ran_recently": True, "failing": 0}


@pytest.mark.parametrize("extra", [
    "disk:alert", "free_text:alert", "edge_report:failed", "estimated_spend:alert:abc",
    "call_usage:alert\n", "call_usage", "call_usage:alert:" + "0" * 601,
])
def test_large_failure_lists_accept_only_distinct_known_monitor_checks(extra):
    start = ",".join(name + ":alert" for name in LAYOUT[:16])
    assert alerts._valid_detail(start)
    assert alerts._valid_detail(start + ",call_usage:alert")
    assert not alerts._valid_detail(start + "," + extra)
