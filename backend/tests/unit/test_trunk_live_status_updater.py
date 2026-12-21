from __future__ import annotations

import importlib.util
from pathlib import Path


SCRIPT = Path(__file__).parents[2] / "scripts" / "trunk_live_status_updater.py"
SPEC = importlib.util.spec_from_file_location("trunk_live_status_updater", SCRIPT)
assert SPEC and SPEC.loader
updater = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(updater)


def _trunk(**overrides):
    row = {
        "id": "11111111-1111-1111-1111-111111111111",
        "trunk_name": "tenant-byo",
        "is_active": True,
        "metadata": {"register": True},
    }
    row.update(overrides)
    return row


def test_registration_trunk_requires_loaded_endpoint_and_registration():
    tid = _trunk()["id"]
    endpoint = f"trunk-{tid}"
    registration = f"trunk-{tid}-reg"
    assert updater.status_for(
        _trunk(), {registration: "registered"}, {endpoint}, contact_statuses={endpoint: "reachable"}
    ) == "registered"
    assert updater.status_for(
        _trunk(), {registration: "registered"}, set()
    ) == "missing_config"
    assert updater.status_for(
        _trunk(), {}, {endpoint}
    ) == "unregistered"


def test_ip_auth_trunk_requires_qualified_contact_not_registration():
    tid = _trunk()["id"]
    row = _trunk(metadata={"register": False})
    assert updater.status_for(row, {}, {f"trunk-{tid}"}) == "loaded"
    assert updater.status_for(row, {}, {f"trunk-{tid}"}, contact_statuses={f"trunk-{tid}": "reachable"}) == "reachable"
    assert updater.status_for(row, {}, {f"trunk-{tid}"}, contact_statuses={f"trunk-{tid}": "unreachable"}) == "loaded"
    assert updater.status_for(row, {}, set()) == "missing_config"
    assert updater.status_for(
        row, {}, set(), endpoints_ok=False
    ) == "unknown"


def test_platform_default_uses_hand_managed_registration_and_endpoint(monkeypatch):
    monkeypatch.delenv("PLATFORM_SIP_TRUNK_NAME", raising=False)
    row = _trunk(trunk_name="platform-default", metadata={})
    assert updater.status_for(
        row,
        {"blazedigitel-reg": "registered"},
        {"blazedigitel-endpoint"},
        contact_statuses={"blazedigitel-endpoint": "reachable"},
    ) == "registered"


def test_inactive_cleanup_removes_exact_managed_file_and_reloads_once(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEPHONY_PJSIP_CONF_DIR", str(tmp_path))
    tid = _trunk()["id"]
    target = tmp_path / f"trunk-{tid}.conf"
    target.write_text("secret", encoding="utf-8")
    # Only files older than the activation grace window are orphans.
    import os, time
    os.utime(target, (time.time() - 3600, time.time() - 3600))
    calls: list[str] = []

    def cli(command: str):
        calls.append(command)
        return "", True

    monkeypatch.setattr(updater, "_asterisk_cli", cli)
    count = updater.reconcile_inactive_config_files(
        [_trunk(is_active=False)],
        {f"trunk-{tid}"},
    )
    assert count == 1
    assert not target.exists()
    assert calls == ["pjsip reload"]


def test_inactive_cleanup_never_touches_platform_default(tmp_path, monkeypatch):
    monkeypatch.setenv("TELEPHONY_PJSIP_CONF_DIR", str(tmp_path))
    tid = _trunk()["id"]
    target = tmp_path / f"trunk-{tid}.conf"
    target.write_text("leave-me", encoding="utf-8")
    count = updater.reconcile_inactive_config_files(
        [_trunk(is_active=False, trunk_name="platform-default")],
        {f"trunk-{tid}"},
    )
    assert count == 0
    assert target.exists()


def test_contact_parser_uses_endpoint_and_qualified_state(monkeypatch):
    output = """
 Endpoint:  <Endpoint/CID.....................................>  <State.....>
 Contact:   <Aor/ContactUri..............................> <Hash....> <Status> <RTT(ms)..>
 Endpoint:  trunk-one/15551234567                         Not in use
     Contact:  trunk-one-aor/sip:sip.example.com:5060  1234567890 Avail  2.134
 Endpoint:  trunk-two/15557654321                         Unavailable
     Contact:  trunk-two-aor/sip:dead.example.com:5060 abcdef0123 Unavail nan
 Endpoint:  trunk-three                                 Unavailable
     Contact:  trunk-three-aor/sip:unqualified.example.com 0123456789 NonQual nan
"""
    monkeypatch.setattr(updater, "_asterisk_cli", lambda _command: (output, True))
    states, ok = updater.read_endpoint_contacts()
    assert ok is True
    assert states == {"trunk-one": "reachable", "trunk-two": "unreachable", "trunk-three": "unknown"}


def test_registration_does_not_hide_contact_timeout_or_failed_runtime_query():
    tid = _trunk()["id"]
    endpoint = f"trunk-{tid}"
    reg = {f"trunk-{tid}-reg": "registered"}
    assert updater.status_for(_trunk(), reg, {endpoint}, contact_statuses={endpoint: "unreachable"}) == "unreachable"
    assert updater.status_for(_trunk(), reg, {endpoint}, endpoints_ok=False, contact_statuses={endpoint: "reachable"}) == "unknown"


def test_ip_auth_without_options_preserves_inbound_but_blocks_outbound():
    from datetime import datetime, timezone
    from app.domain.services.telephony.trunk_runtime import evaluate_trunk_runtime

    row = _trunk(metadata={"register": False}, direction="both")
    endpoint = f"trunk-{row['id']}"
    for contacts, present in (({}, True), ({endpoint: "unreachable"}, True), ({}, False)):
        status = updater.status_for(row, {}, {endpoint} if present else set(), contact_statuses=contacts)
        projection = {**row, "live_registration_status": status, "live_status_checked_at": datetime.now(timezone.utc)}
        assert evaluate_trunk_runtime(projection, require_inbound=True).ready is present
        assert evaluate_trunk_runtime(projection, require_inbound=False).ready is False


def test_only_current_ip_holder_writes(monkeypatch):
    from scripts import edge_registration_source as source

    monkeypatch.delenv("TALKY_TRUNK_STATUS_WRITE_IF_LOCAL_IP", raising=False)
    assert source.local_writer()
    monkeypatch.setenv("TALKY_TRUNK_STATUS_WRITE_IF_LOCAL_IP", "10.10.1.20")
    lines = ["1: eth0 inet 10.10.1.201/32"]
    monkeypatch.setattr(source.subprocess, "check_output", lambda *a, **kw: lines[0])
    assert not source.local_writer()
    lines[0] = "1: eth0 inet 10.10.1.20/32"
    assert source.local_writer()


def test_edge_registration_requires_correct_domain_and_enabled_record():
    from scripts.edge_registration_source import registration_status

    trunk = _trunk(auth_username="101", sip_domain="sip.example.com", deleted_at=None)
    name = f"trunk-{trunk['id']}-reg"
    record = {"AOR": "sip:101@sip.example.com", "state": "REGISTERED_STATE", "enabled": "yes"}
    assert registration_status([trunk], [record]) == {name: "registered"}
    assert registration_status([trunk], [dict(record, enabled="no")]) == {name: "unregistered"}
    assert registration_status([trunk], [dict(record, AOR="sip:101@other.example.com")]) == {}
