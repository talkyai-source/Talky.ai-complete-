"""One live machine must not hide another machine's failure."""
from datetime import datetime, timezone

from fakeredis.aioredis import FakeRedis
import pytest

from app.api.v1.endpoints.health import read_worker_heartbeats
from app.core import operational_alerts as alerts
from scripts import healthwatch, healthwatch_layout as layout


@pytest.mark.asyncio
async def test_health_reports_do_not_clear_each_other(monkeypatch):
    monkeypatch.setenv("TALKY_WATCH_NODES", "app1,app2")
    monkeypatch.setenv("TALKY_SERVER_ROLES", "app")
    async with FakeRedis() as client:
        for node, status in (("app1", "alert"), ("app2", "ok")):
            monkeypatch.setenv("TALKY_SERVER_NAME", node)
            await healthwatch._record_run(client, datetime.now(timezone.utc))
            await healthwatch._record_failing_checks(client, {"disk": {"status": status}})
        assert await alerts.healthwatch_public_state(client) == {
            "clear": False, "failing": 1, "ran_recently": True,
        }
        await client.delete(alerts.HEALTHWATCH_LAST_RUN_KEY + ":app2")
        assert not (await alerts.healthwatch_public_state(client))["ran_recently"]


@pytest.mark.asyncio
async def test_role_heartbeat_cannot_hide_missing_instance(monkeypatch):
    monkeypatch.setenv("TALKY_VOICE_NODES", "app1,app2")
    async with FakeRedis() as client:
        await client.set("voice:heartbeat_ts", 99)
        await client.set("voice:heartbeat_ts:app1", 99)
        rows = await read_worker_heartbeats(client, now=100)
        assert [item["healthy"] for item in rows if item["name"] == "voice"] == [True, False]
        assert [item["node"] for item in rows if item["name"] == "voice"] == ["app1", "app2"]
        monkeypatch.delenv("TALKY_VOICE_NODES")
        single = await read_worker_heartbeats(client, now=100)
        voice, = [row for row in single if row["name"] == "voice"]
        assert "node" not in voice and voice["healthy"]


@pytest.mark.asyncio
async def test_missing_unknown_and_recovered_phone_owner():
    async with FakeRedis() as client:
        assert await layout.phone_owner(client, 1) == {"status": "ok"}
        assert await layout.phone_owner(client, 122) == {"status": "alert"}
        await client.set("telephony:ari_owner", "unknown:0")
        assert await layout.phone_owner(client, 123) == {"status": "alert"}
        await client.set("telephony:ari_owner", "app2:0123abcd")
        assert await layout.phone_owner(client, 124) == {"status": "ok"}


@pytest.mark.asyncio
async def test_address_checks_require_fresh_reports_and_exactly_one_holder(monkeypatch):
    monkeypatch.setenv("TALKY_HA_VIPS", "10.10.1.20")
    monkeypatch.setenv("TALKY_SIP_VIPS", "10.10.1.20")
    async with FakeRedis() as client:
        async def state():
            return (await layout.address_status(client))["sip_addresses"]["status"]

        assert await state() == "unavailable"
        await layout.publish_addresses(client, "sip1", [])
        await layout.publish_addresses(client, "sip2", [])
        assert await state() == "alert"
        await layout.publish_addresses(client, "sip1", ["10.10.1.20"])
        assert await state() == "ok"
        await layout.publish_addresses(client, "sip2", ["10.10.1.20"])
        assert await state() == "alert"


def test_restore_drill_claim_requires_actual_recovery_and_a_fresh_timestamp(tmp_path):
    import json

    path = tmp_path / "drill.json"
    path.write_text("{}", encoding="utf-8")
    now = datetime.now(timezone.utc)

    def check(age):
        return layout.receipt_status(path, 86400, now.timestamp() + age, restore=True)["status"]

    assert check(0) == "unavailable"
    data = dict(operation="pitr_restore", started=True, mode="target_time",
                completed_at=now.isoformat(), status="prepared")
    path.write_text(json.dumps(data), encoding="utf-8")
    assert check(0) == "alert"
    path.write_text(json.dumps(dict(data, status="recovered")), encoding="utf-8")
    assert check(0) == "ok"
    assert check(86401) == "alert"


def test_leader_and_lag_are_independent():
    payload = {"members": [{"role": "leader", "state": "running"},
                           {"role": "replica", "state": "streaming", "lag": 20}]}
    assert all(item["status"] == "ok" for item in layout.cluster_status(payload).values())
    payload["members"][1]["lag"] = 2000000
    assert layout.cluster_status(payload)["replication_lag"]["status"] == "alert"
    payload["members"][1]["role"] = "leader"
    assert layout.cluster_status(payload)["database_leader"]["status"] == "alert"


@pytest.mark.asyncio
async def test_edge_report_is_expiring_and_bound_to_the_paired_host(tmp_path, monkeypatch):
    import json

    monkeypatch.setenv("TALKY_SERVER_NAME", "edge1")
    monkeypatch.setenv("TALKY_HA_VIPS", "10.10.0.7")
    monkeypatch.setattr(layout, "local_addresses", lambda: {"10.10.0.7", "10.10.0.8"})
    layout.write_edge_report({"disk": {"status": "ok"}}, 100.0, tmp_path)
    doc = json.loads((tmp_path / "edge.json").read_text())
    assert doc["held"] == ["10.10.0.7"]
    async with FakeRedis() as client:
        for name, now in [("edge2", 115), ("edge1", 250), ("edge1", 90)]:
            with pytest.raises(ValueError):
                await layout.relay_edge(client, name, doc, now)
        assert await layout.relay_edge(client, "edge1", doc, 225) == {"status": "ok"}
        assert 0 < await client.ttl("talky:watch:addresses:edge1") <= 25
        doc["healthy"] = False
        assert (await layout.relay_edge(client, "edge1", doc, 226))["status"] == "alert"
        assert await client.get("talky:healthwatch:failing:edge1")


@pytest.mark.asyncio
async def test_two_database_views_must_agree_on_leader(monkeypatch):
    import json

    def snapshot(url):
        return json.dumps({"members": [
            {"name": url, "role": "leader", "state": "running"},
            {"name": "other", "role": "replica", "lag": 1, "state": "streaming"},
        ]})

    monkeypatch.setattr(layout, "_read", snapshot)
    report = await layout.patroni_status(["first", "second"])
    assert report["database_leader"]["status"] == "alert"
    monkeypatch.setattr(layout, "_read", lambda _: snapshot("same"))
    assert (await layout.patroni_status(["first", "second"]))["database_leader"]["status"] == "ok"


@pytest.mark.asyncio
async def test_each_app_probes_only_its_own_listener(monkeypatch):
    monkeypatch.setenv("TALKY_PRIVATE_IP", "10.10.1.32")
    monkeypatch.setenv("TALKY_SERVER_NAME", "app2")
    monkeypatch.setenv("TALKY_SERVER_ROLES", "app")
    monkeypatch.setenv("TALKY_SINGLETON", "no")
    monkeypatch.setenv("TALKY_LB_HEALTH_PORT", "8030")
    seen = []
    monkeypatch.setattr(layout, "_read", seen.append)
    async with FakeRedis() as client:
        assert (await layout.observe(client))["app_target"] == {"status": "ok"}
        assert seen == ["http://10.10.1.32:8030/health"]
        assert await client.get("talky:watch:target:app2") == b"up"
        assert 0 < await client.ttl("talky:watch:target:app2") <= 150
