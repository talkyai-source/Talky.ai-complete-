"""Exercise deployment ordering without a shell, a network, or a real service."""
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess
import sys

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts/ha"))
import phone_lock_holder as lease
import role_deploy as deploy
import verify_role_step as verify

NODES = deploy.topology(["app1 app1-host app 10.10.1.31 yes", "app2 app2-host app 10.10.1.32 no"])
CANDIDATE = "c" * 40
OLD = "d" * 40


def approval():
    now = datetime.now(timezone.utc)
    return dict(kind="phone_owner_transfer", candidate=CANDIDATE, nonce="a" * 32,
                inbound_frozen=True, outbound_frozen=True,
                approved_at=(now - timedelta(seconds=5)).isoformat(),
                expires_at=(now + timedelta(minutes=5)).isoformat(),
                **{"from": "app1", "to": "app2"})


class Hosts:
    def __init__(self, migration=False, fail=None):
        self.owner = "app1"
        self.migration = migration
        self.events = []
        self.drained = set()
        self.fail = fail
        self.copies = {"app1": OLD, "app2": OLD}
        self.applied = 0

    def __call__(self, node, action, candidate, *args, data=""):
        name = node.name
        assert candidate == CANDIDATE
        self.events.append((name, action))
        if self.fail == (name, action):
            self.fail = None
            raise subprocess.CalledProcessError(1, "stub")
        if action == "parity":
            names = deploy.parity.all_names()
            return json.dumps(deploy.parity.build_report(names, {s: str(i) for i, s in enumerate(names)},
                                                         data.strip(), name))
        if action == "prepare":
            return json.dumps(dict(old=self.copies[name], candidate=candidate, migration=self.migration))
        if action == "migrate":
            assert node.singleton and not self.drained
            self.applied += 1
        if action == "status":
            return json.dumps(dict(node=name, owner=name == self.owner, holder=self.owner,
                                   telephony_enabled=True, connected=True, sessions=0))
        if action == "drain":
            assert name != self.owner and not self.drained and args[0] == self.owner
            self.drained.add(name)
        if action in {"switch", "rollback"}:
            assert name in self.drained and name != self.owner
            self.copies[name] = candidate if action == "switch" else args[0]
        if action == "confirm-owner":
            assert name == self.owner and name not in self.drained
            return name
        if action == "health":
            assert self.copies[name] == args[0]
        if action == "return":
            self.drained.remove(name)
        if action == "move":
            assert not self.drained and self.owner == name and self.copies[args[0]] == CANDIDATE
            assert json.loads(data)["to"] == args[0]
            self.owner = args[0]
        return ""


def run(tmp_path, stub, changes=None):
    file = tmp_path / "move.json"
    file.write_text(json.dumps({**approval(), **(changes or {})}))
    return deploy.rollout(NODES, CANDIDATE, file, invoke=stub, pause=lambda _: None)


def test_single_migration_standby_first_lock_move_then_owner(tmp_path):
    stub = Hosts(migration=True)
    assert run(tmp_path, stub) == "app2"
    assert stub.applied == 1 and not stub.drained
    assert stub.events.index(("app1", "migrate")) < stub.events.index(("app2", "drain"))
    assert stub.events.index(("app2", "return")) < stub.events.index(("app1", "move"))
    assert stub.events.index(("app1", "move")) < stub.events.index(("app1", "drain"))
    for name in ("app1", "app2"):
        order = [action for n, action in stub.events if name == n]
        assert order.index("compatibility") < order.index("drain") < order.index("switch")
        assert order.index("switch") < order.index("health") < order.index("return")


@pytest.mark.parametrize("migrated", [True, False])
@pytest.mark.parametrize("which", ["app1", "app2"])
def test_failure_never_takes_down_both_nodes(tmp_path, migrated, which):
    stub = Hosts(migrated, (which, "health"))
    with pytest.raises(subprocess.CalledProcessError):
        run(tmp_path, stub)
    assert stub.owner not in stub.drained
    assert ((which, "rollback") in stub.events) is not migrated
    assert (which in stub.drained) is migrated
    if which == "app2":
        assert ("app1", "move") not in stub.events
        assert ("app1", "switch") not in stub.events


@pytest.mark.parametrize("change", [
    {"inbound_frozen": False}, {"outbound_frozen": 1}, {"candidate": OLD},
    {"from": "app2"}, {"expires_at": "2001-01-01T00:00:00Z"}, {"nonce": "../unsafe"},
])
def test_missing_freeze_cannot_stop_the_owner(tmp_path, change):
    stub = Hosts()
    with pytest.raises(verify.Refused):
        run(tmp_path, stub, change)
    assert not stub.drained and ("app1", "move") not in stub.events


def test_approval_consumed_once_and_observation_is_independent(tmp_path):
    doc = approval()
    verify.consume_move(doc, tmp_path)
    with pytest.raises(FileExistsError):
        verify.consume_move(doc, tmp_path)
    now = datetime.now(timezone.utc)
    dates = dict(started_at=now.isoformat(), finished_at=now.isoformat())
    observation = dict(kind="read_only_non_atomic_observation", complete=True, all_zero_observed=True,
                       observations={n: dict(count=0, error=None, **dates) for n in verify.COUNTERS}, **dates)
    verify.validate_observation(observation, now, verify.when(doc["approved_at"]))
    for invalid in (False, None, 1):
        observation["observations"]["gateway_sessions"]["count"] = invalid
        with pytest.raises(verify.Refused):
            verify.validate_observation(observation, now, verify.when(doc["approved_at"]))


@pytest.mark.parametrize("expired", [False, True])
def test_move_verifies_time_after_reading_the_entire_observation(tmp_path, monkeypatch, expired):
    # The shell starts the validator and the live count reader concurrently.
    instant = datetime.now(timezone.utc)
    finished = instant + timedelta(seconds=2)
    doc = approval()
    if expired:
        doc["expires_at"] = (instant + timedelta(seconds=1)).isoformat()
    path = tmp_path / "approval"
    path.write_text(json.dumps(doc), encoding="utf-8")
    used = tmp_path / "used"

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    class Pipe:
        def read(self):
            nonlocal instant
            # A live reader can block before delivering its result. For the
            # expiry case even a zero observation made before expiry is unsafe.
            stamp = instant if expired else finished
            dates = dict(started_at=instant.isoformat(), finished_at=stamp.isoformat())
            instant = finished
            return json.dumps(dict(kind="read_only_non_atomic_observation", **dates,
                                   complete=True, all_zero_observed=True,
                                   observations={name: dict(count=0, error=None, **dates)
                                                 for name in verify.COUNTERS}))

    monkeypatch.setattr(verify, "datetime", Clock)
    monkeypatch.setattr(sys, "stdin", Pipe())
    monkeypatch.setattr(sys, "argv", [
        "verify_role_step.py", "--owner", "app1", "--peer", "app2",
        "--candidate", CANDIDATE, "--approval", str(path), "--observe", "--consume", str(used),
    ])
    assert verify.main() == int(expired)
    assert (used / doc["nonce"]).exists() is (not expired)


def test_rejects_partial_identity_and_ambiguous_ownership():
    assert lease.holder("app1:1234abcd", 1) == "app1"
    for value, ttl in (("app1", 100), ("app1:1234abcd", -1), (None, 5)):
        with pytest.raises(ValueError):
            lease.holder(value, ttl)
    claims = [dict(node=n.name, holder=n.name, owner=True, connected=True, telephony_enabled=True) for n in NODES]
    with pytest.raises(verify.Refused):
        deploy.check_ownership(NODES, claims)
    claims[1]["owner"] = False
    with pytest.raises(verify.Refused):
        deploy.check_ownership(NODES, claims)


@pytest.mark.parametrize("other", ["", "app2 first app 10.10.1.32 no", "app2 second app 10.10.1.31 no",
                                   "app2 second app 10.10.1.32 yes", "app2 bad;host app 10.10.1.32 no"])
def test_one_host_duplicate_or_unsafe_topology_refused(other):
    with pytest.raises(verify.Refused):
        deploy.topology(["app1 first app 10.10.1.31 yes", other])


def test_two_empty_required_settings_are_still_invalid():
    reports = [deploy.parity.build_report(deploy.parity.all_names(), {}, "x" * 36, node.name) for node in NODES]
    with pytest.raises(verify.Refused):
        deploy.verify_settings(NODES, reports)
