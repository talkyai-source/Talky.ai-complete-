"""Tests for the database pair's configuration templates (``infra/ha/data``).

Every template is rendered with ``infra/ha/render.py`` for each server that
uses it, from the example inventory, and the rendered text is checked for the
layout's rules: no secret in any rendered file, today's tuning carried, the
pair differing only where it must. Light style: standard library only (a YAML
parser is used only if one happens to be importable), never imports ``app``.
Runs directly (``python -I backend/tests/unit/test_infra_ha_data.py``) and
under pytest. ``HA_DATA_DIR`` may point the tests at another copy of the
templates and ``HA_RENDER_PY`` at another renderer.
"""
from __future__ import annotations

import configparser
import importlib.util
import ipaddress
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

try:  # optional: never a dependency of this test
    import yaml
except ImportError:  # pragma: no cover - depends on the interpreter
    yaml = None

ROOT = Path(__file__).resolve().parents[3]
RENDER_PY = Path(os.environ.get("HA_RENDER_PY", ROOT / "infra" / "ha" / "render.py"))
DATA = Path(os.environ.get("HA_DATA_DIR", ROOT / "infra" / "ha" / "data"))
EXAMPLE = ROOT / "infra" / "ha" / "inventory.example"
FRAGMENT = EXAMPLE / "10-data.env"
COMPOSE = ROOT / "backend" / "deploy" / "infra" / "compose.prod.yml"
PITR_PY = ROOT / "scripts" / "database" / "pitr.py"
CHECK_SH = DATA / "check_syntax.sh"
README = DATA / "README.md"

# template -> the servers that use it (check_syntax.sh must list the same)
USES = {
    "patroni/patroni.yml.tmpl": ("db1", "db2"),
    "etcd/etcd.conf.yml.tmpl": ("db1", "db2", "app1"),
    "haproxy/haproxy-data.cfg.tmpl": ("app1", "app2", "sip1", "sip2"),
    "redis/redis.conf.tmpl": ("db1", "db2"),
    "redis/sentinel.conf.tmpl": ("db1", "db2", "app1"),
    "pgbouncer/pgbouncer.ini.tmpl": ("app1", "app2", "sip1", "sip2"),
}
PATRONI = "patroni/patroni.yml.tmpl"
ETCD = "etcd/etcd.conf.yml.tmpl"
HAPROXY = "haproxy/haproxy-data.cfg.tmpl"
REDIS = "redis/redis.conf.tmpl"
SENTINEL = "redis/sentinel.conf.tmpl"
PGBOUNCER = "pgbouncer/pgbouncer.ini.tmpl"


def _load_render():
    spec = importlib.util.spec_from_file_location("ha_render_for_data_tests", RENDER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load_render()
INVENTORY = render.load_inventory(EXAMPLE)


def _render(template: str, node: str, **overrides: str) -> str:
    values = dict(INVENTORY)
    values.update(overrides)
    text = (DATA / template).read_text(encoding="utf-8")
    return render.render_text(text, render.node_values(values, node), template_name=template)


def _lines(text: str, comment: str = "#") -> list[str]:
    """Stripped lines without blanks and full-line comments."""
    return [s for s in (line.strip() for line in text.splitlines()) if s and not s.startswith(comment)]


def _comment_char(template: str) -> str:
    return ";" if template.endswith(".ini.tmpl") else "#"


def _fragment_names(path: Path) -> list[str]:
    names = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.append(line.split("=", 1)[0].strip())
    return names


def _compose_postgres_flags() -> dict[str, str]:
    """The ``-c name=value`` flags of today's PostgreSQL container."""
    flags = {}
    for line in COMPOSE.read_text(encoding="utf-8").splitlines():
        match = re.match(r"\s*-\s+([a-z_]+)=([^\s#]+)", line)
        if match:
            flags[match.group(1)] = match.group(2)
    return flags


def _compose_redis_flags() -> dict[str, str]:
    """The ``--name value`` pairs after ``- redis-server`` in today's Redis container."""
    lines = COMPOSE.read_text(encoding="utf-8").splitlines()
    start = next(i for i, line in enumerate(lines) if line.strip() == "- redis-server")
    items = []
    for line in lines[start + 1:]:
        match = re.match(r"\s*-\s+(.+?)\s*$", line)
        if not match:
            break
        items.append(match.group(1).strip('"'))
    return {items[i][2:]: items[i + 1] for i in range(0, len(items) - 1, 2) if items[i].startswith("--")}


def _differing_lines(first: str, second: str) -> list[tuple[str, str]]:
    a, b = first.splitlines(), second.splitlines()
    assert len(a) == len(b), "the two renders must have the same lines"
    return [(x.strip(), y.strip()) for x, y in zip(a, b) if x != y]


def _haproxy_sections(text: str) -> dict[str, list[str]]:
    sections: dict[str, list[str]] = {}
    current = None
    for line in _lines(text):
        head = line.split()
        if head[0] in ("global", "defaults", "frontend", "backend", "listen"):
            current = " ".join(head)
            sections[current] = []
        elif current is None:
            raise AssertionError(f"line outside a section: {line}")
        else:
            sections[current].append(line)
    return sections


def _seconds(value: str) -> int:
    units = {"s": 1, "m": 60, "h": 3600, "d": 86400}
    return int(value[:-1]) * units[value[-1]]


def _real_bash() -> str | None:
    git_bash = Path("C:/Program Files/Git/bin/bash.exe")
    if git_bash.exists():
        return str(git_bash)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


BASH = _real_bash()


class RenderEveryTemplateTests(unittest.TestCase):
    def test_every_template_is_listed_and_renders_for_each_server_that_uses_it(self) -> None:
        on_disk = sorted(p.relative_to(DATA).as_posix() for p in DATA.rglob("*.tmpl"))
        self.assertEqual(on_disk, sorted(USES))
        for template, nodes in USES.items():
            for node in nodes:
                with self.subTest(template=template, node=node):
                    self.assertTrue(_lines(_render(template, node), _comment_char(template)))

    def test_no_rendered_file_holds_change_me_a_placeholder_or_a_secret_file_content(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            overrides = {}
            sentinels = []
            for name in sorted(n for n in INVENTORY if n.endswith("_FILE")):
                sentinel = f"zz-content-of-{name.lower()}-must-not-appear-zz"
                target = Path(tmp) / f"{name.lower()}.txt"
                target.write_text(sentinel + "\n", encoding="utf-8")
                overrides[name] = target.as_posix()
                sentinels.append(sentinel)
            self.assertGreaterEqual(len(sentinels), 7, "every secret and key file is a _FILE name")
            for template, nodes in USES.items():
                for node in nodes:
                    for values in ({}, overrides):
                        with self.subTest(template=template, node=node, files="temp" if values else "example"):
                            text = _render(template, node, **values)
                            self.assertNotIn("CHANGE_ME", text)
                            self.assertNotIn("${", text)
                            for sentinel in sentinels:
                                self.assertNotIn(sentinel, text)

    def test_no_rendered_file_sets_a_password(self) -> None:
        forbidden = re.compile(
            r"^(requirepass|masterauth|masteruser|sentinel\s+auth-pass|sentinel\s+sentinel-pass|user\s+\S+\s.*>)"
            r"|^password\s*:|^PATRONI_\w+\s*=",
            re.IGNORECASE,
        )
        for template, nodes in USES.items():
            for node in nodes:
                with self.subTest(template=template, node=node):
                    for line in _lines(_render(template, node), _comment_char(template)):
                        self.assertIsNone(forbidden.search(line), line)


class FragmentTests(unittest.TestCase):
    def test_the_fragment_repeats_no_name_of_another_fragment_or_itself(self) -> None:
        mine = _fragment_names(FRAGMENT)
        self.assertEqual(len(mine), len(set(mine)), "a name appears twice in 10-data.env")
        others = [p for p in sorted(EXAMPLE.glob("*.env")) if p.name != FRAGMENT.name]
        self.assertIn("00-servers.env", [p.name for p in others])
        for other in others:
            with self.subTest(fragment=other.name):
                self.assertEqual(sorted(set(mine) & set(_fragment_names(other))), [])

    def test_every_name_of_the_fragment_is_used_and_none_is_a_secret(self) -> None:
        used = set()
        for template in USES:
            used.update(re.findall(r"\$\{(\w+)\}", (DATA / template).read_text(encoding="utf-8")))
        for name in _fragment_names(FRAGMENT):
            with self.subTest(name=name):
                self.assertIn(name, used, "unused inventory name")
                if name.endswith("_FILE"):
                    self.assertTrue(INVENTORY[name].startswith("/"), "a _FILE value is an absolute path on the server")
                else:
                    self.assertNotRegex(name, r"PASS|SECRET|TOKEN|CREDENTIAL")

    def test_the_example_replicates_asynchronously(self) -> None:
        self.assertEqual(INVENTORY["SYNC_REPLICATION"], "false")


class PatroniTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _render(PATRONI, "db1")
        self.lines = _lines(self.text)

    def _has(self, name: str, value: str) -> None:
        self.assertTrue(
            f"{name}: {value}" in self.lines or f'{name}: "{value}"' in self.lines,
            f"{name}: {value} is not in the rendered Patroni file",
        )

    def test_max_connections_is_300(self) -> None:
        self._has("max_connections", "300")

    def test_todays_postgres_flags_are_all_carried(self) -> None:
        flags = _compose_postgres_flags()
        self.assertGreaterEqual(len(flags), 9, "compose.prod.yml flags were not found")
        for name, value in flags.items():
            with self.subTest(flag=name):
                self._has(name, value)
        self.assertIn("- data-checksums", self.lines)
        self.assertIn("pg_ctl_timeout: 60", self.lines)

    def test_replication_settings(self) -> None:
        self._has("use_pg_rewind", "true")
        self._has("use_slots", "true")
        self._has("synchronous_mode", "false")
        self._has("synchronous_mode_strict", "false")

    def test_archive_settings_equal_what_pitr_prints(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", str(PITR_PY), "archive-settings",
             "--archive-dir", INVENTORY["PG_WAL_ARCHIVE_DIR"], "--platform", "linux"],
            capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        expected = {}
        for line in result.stdout.splitlines():
            name, value = (part.strip() for part in line.split("=", 1))
            if value.startswith("'") and value.endswith("'"):
                value = value[1:-1].replace("''", "'")
            expected[name] = value
        self.assertEqual(sorted(expected), ["archive_command", "archive_mode", "archive_timeout", "wal_level"])
        for name, value in expected.items():
            with self.subTest(setting=name):
                self._has(name, value)

    def test_rest_api_and_postgres_listen_on_the_nodes_private_address(self) -> None:
        ip = INVENTORY["DB1_PRIVATE_IP"]
        self.assertIn("name: db1", self.lines)
        self.assertEqual(self.lines.count(f"listen: {ip}:8008"), 1)
        self.assertEqual(self.lines.count(f"connect_address: {ip}:8008"), 1)
        self.assertEqual(self.lines.count(f"listen: {ip}:5432"), 1)
        self.assertEqual(self.lines.count(f"connect_address: {ip}:5432"), 1)

    def test_primary_lease_leaves_room_for_election_and_proxy_checks(self) -> None:
        for node in USES[PATRONI]:
            with self.subTest(node=node):
                lines = _lines(_render(PATRONI, node))
                timings = {
                    name: int(value)
                    for name, sep, value in (line.partition(": ") for line in lines)
                    if sep and name in {"ttl", "loop_wait", "retry_timeout"}
                }
                self.assertEqual(timings, {"ttl": 20, "loop_wait": 5, "retry_timeout": 7})
                self.assertLessEqual(
                    timings["loop_wait"] + 2 * timings["retry_timeout"], timings["ttl"]
                )

    def test_all_three_etcd_members_are_listed(self) -> None:
        for member in ("DB1_PRIVATE_IP", "DB2_PRIVATE_IP", "APP1_PRIVATE_IP"):
            with self.subTest(member=member):
                self.assertIn(f"- {INVENTORY[member]}:2379", self.lines)

    def test_pg_hba_allows_tls_from_the_private_network_only(self) -> None:
        private = ipaddress.ip_network(INVENTORY["PRIVATE_CIDR"])
        rules = [line[2:].split() for line in self.lines if line.startswith(("- local ", "- host"))]
        self.assertEqual(len(rules), 5)
        self.assertNotEqual(INVENTORY["PG_SUPERUSER_NAME"], INVENTORY["PG_BACKUP_USER"])
        self.assertEqual([r for r in rules if r[0] == "local"], [
            ["local", "all", INVENTORY["PG_SUPERUSER_NAME"], "peer"],
            ["local", "all", INVENTORY["PG_BACKUP_USER"], "scram-sha-256"],
        ])
        for rule in rules:
            with self.subTest(rule=" ".join(rule)):
                if rule[0] == "local":
                    continue
                self.assertEqual(rule[0], "hostssl")
                self.assertTrue(ipaddress.ip_network(rule[3]).subnet_of(private))
                self.assertEqual(rule[4], "scram-sha-256")
        self.assertIn(["hostssl", "all", "all", str(private), "scram-sha-256"], rules)

    def test_tls_and_secrets_come_from_files(self) -> None:
        self._has("ssl", "on")
        tls_files = (INVENTORY["PG_TLS_CERT_FILE"], INVENTORY["PG_TLS_KEY_FILE"])
        self._has("ssl_cert_file", tls_files[0])
        self._has("ssl_key_file", tls_files[1])
        self.assertIn(INVENTORY["PG_PATRONI_ENV_FILE"], self.text)

    @unittest.skipIf(yaml is None, "no YAML parser importable; the plain-text checks above stand in")
    def test_parses_as_yaml_with_the_expected_structure(self) -> None:
        for node in USES[PATRONI]:
            with self.subTest(node=node):
                doc = yaml.safe_load(_render(PATRONI, node))
                ip = INVENTORY[f"{node.upper()}_PRIVATE_IP"]
                dcs = doc["bootstrap"]["dcs"]
                params = dcs["postgresql"]["parameters"]
                self.assertEqual(doc["name"], node)
                self.assertEqual(doc["restapi"]["listen"], f"{ip}:8008")
                self.assertEqual(doc["postgresql"]["listen"], f"{ip}:5432")
                self.assertEqual(params["max_connections"], 300)
                self.assertIs(dcs["synchronous_mode"], False)
                self.assertIs(dcs["postgresql"]["use_pg_rewind"], True)
                for name, value in _compose_postgres_flags().items():
                    self.assertEqual(str(params[name]), value, name)
                self.assertEqual(
                    doc["etcd3"]["hosts"],
                    [f"{INVENTORY[m]}:2379" for m in ("DB1_PRIVATE_IP", "DB2_PRIVATE_IP", "APP1_PRIVATE_IP")],
                )
                self.assertEqual(sorted(doc["postgresql"]["authentication"]["superuser"]), ["username"])
                self.assertIn("data-checksums", doc["bootstrap"]["initdb"])

    def test_sync_replication_switches_the_synchronous_setting_and_nothing_else(self) -> None:
        for node in USES[PATRONI]:
            with self.subTest(node=node):
                changed = _differing_lines(_render(PATRONI, node), _render(PATRONI, node, SYNC_REPLICATION="true"))
                self.assertEqual(changed, [("synchronous_mode: false", "synchronous_mode: true")])
        for template, nodes in USES.items():
            if template != PATRONI:
                with self.subTest(template=template):
                    self.assertEqual(_render(template, nodes[0]), _render(template, nodes[0], SYNC_REPLICATION="true"))


class EtcdTests(unittest.TestCase):
    def test_patroni_can_reach_the_v3_gateway_on_every_member(self) -> None:
        for node in USES[ETCD]:
            with self.subTest(node=node):
                text = _render(ETCD, node)
                directives = [line for line in _lines(text) if line.startswith("enable-grpc-gateway:")]
                self.assertEqual(directives, ["enable-grpc-gateway: true"])
                if yaml is not None:
                    self.assertIs(yaml.safe_load(text)["enable-grpc-gateway"], True)

    def test_three_members_and_each_node_is_one_of_them(self) -> None:
        cluster = (
            f"initial-cluster: db1=http://{INVENTORY['DB1_PRIVATE_IP']}:2380,"
            f"db2=http://{INVENTORY['DB2_PRIVATE_IP']}:2380,app1=http://{INVENTORY['APP1_PRIVATE_IP']}:2380"
        )
        for node in USES[ETCD]:
            with self.subTest(node=node):
                lines = _lines(_render(ETCD, node))
                ip = INVENTORY[f"{node.upper()}_PRIVATE_IP"]
                self.assertIn(f"name: {node}", lines)
                self.assertIn(cluster, lines)
                self.assertIn(f"listen-client-urls: http://{ip}:2379,http://127.0.0.1:2379", lines)
                self.assertIn(f"listen-peer-urls: http://{ip}:2380", lines)
                self.assertIn(f"advertise-client-urls: http://{ip}:2379", lines)

    @unittest.skipIf(yaml is None, "no YAML parser importable")
    def test_parses_as_yaml(self) -> None:
        for node in USES[ETCD]:
            with self.subTest(node=node):
                self.assertEqual(yaml.safe_load(_render(ETCD, node))["name"], node)


class HaproxyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.text = _render(HAPROXY, "app1")
        self.sections = _haproxy_sections(self.text)
        self.pg = self.sections["listen talky_postgres_primary"]
        self.redis = self.sections["listen talky_redis_master"]

    def test_only_the_two_listeners_and_both_on_loopback(self) -> None:
        self.assertEqual(sorted(self.sections), ["listen talky_postgres_primary", "listen talky_redis_master"])
        binds = [line for lines in self.sections.values() for line in lines if line.startswith("bind ")]
        self.assertEqual(sorted(binds), ["bind 127.0.0.1:5432", "bind 127.0.0.1:6379"])
        self.assertIn("bind 127.0.0.1:5432", self.pg)
        self.assertIn("bind 127.0.0.1:6379", self.redis)

    def test_postgres_follows_patroni_on_port_8008_and_drops_sessions_on_change(self) -> None:
        self.assertIn("mode tcp", self.pg)
        self.assertIn("option httpchk GET /primary", self.pg)
        self.assertIn("http-check expect status 200", self.pg)
        self.assertIn(f"server db1 {INVENTORY['DB1_PRIVATE_IP']}:5432 check port 8008", self.pg)
        self.assertIn(f"server db2 {INVENTORY['DB2_PRIVATE_IP']}:5432 check port 8008", self.pg)
        self.assertTrue(any(l.startswith("default-server ") and "on-marked-down shutdown-sessions" in l for l in self.pg))
        self.assertIn("timeout client 30m", self.pg)
        self.assertIn("timeout server 30m", self.pg)

    def test_database_proxy_checks_the_primary_each_second(self) -> None:
        defaults = [line for line in self.pg if line.startswith("default-server ")]
        self.assertEqual(len(defaults), 1)
        self.assertIn("inter 1s fall 3 rise 2", defaults[0])

    def test_new_listeners_wait_for_live_role_checks_before_admitting_sessions(self) -> None:
        for name, lines in self.sections.items():
            with self.subTest(listener=name):
                self.assertIn("load-server-state-from-file none", lines)
                defaults = [line for line in lines if line.startswith("default-server ")]
                self.assertEqual(len(defaults), 1)
                self.assertIn("init-state fully-down", defaults[0])
                self.assertLess(lines.index(defaults[0]), next(
                    index for index, line in enumerate(lines) if line.startswith("server ")
                ))

    def test_redis_check_logs_in_as_the_check_user_and_expects_the_master_role(self) -> None:
        self.assertIn("mode tcp", self.redis)
        self.assertIn("option tcp-check", self.redis)
        login = f'tcp-check send "AUTH {INVENTORY["REDIS_CHECK_USER"]} $TALKY_REDIS_CHECK_PASS\\r\\n"'
        self.assertIn(login, self.redis)
        self.assertLess(self.redis.index(login), self.redis.index("tcp-check expect string role:master"))
        self.assertIn(f"server db1 {INVENTORY['DB1_PRIVATE_IP']}:6379 check", self.redis)
        self.assertIn(f"server db2 {INVENTORY['DB2_PRIVATE_IP']}:6379 check", self.redis)
        self.assertTrue(any(l.startswith("default-server ") and "on-marked-down shutdown-sessions" in l for l in self.redis))
        self.assertIn("stick on dst", self.redis)
        self.assertIn(INVENTORY["HAPROXY_DATA_ENV_FILE"], self.text)

    def test_redis_refuses_connections_during_startup_and_conflicting_roles(self) -> None:
        admission = [line for line in self.redis if line.startswith("tcp-request connection ")]
        self.assertEqual(admission, [
            "tcp-request connection reject if { uptime lt 5 }",
            "tcp-request connection reject unless { nbsrv(talky_redis_master) eq 1 }",
        ])
        self.assertLess(self.redis.index(admission[-1]), self.redis.index("stick on dst"))
        self.assertIn("default-server inter 1s fall 2 rise 2 init-state fully-down "
                      "on-marked-down shutdown-sessions", self.redis)

    def test_redis_timeouts_outlast_idle_pub_sub(self) -> None:
        for kind in ("client", "server", "tunnel"):
            with self.subTest(timeout=kind):
                line = next(l for l in self.redis if l.startswith(f"timeout {kind} "))
                self.assertGreaterEqual(_seconds(line.split()[2]), 3600)

    def test_the_same_file_on_every_application_and_sip_server(self) -> None:
        for node in USES[HAPROXY][1:]:
            with self.subTest(node=node):
                self.assertEqual(_render(HAPROXY, node), self.text)


class RedisTests(unittest.TestCase):
    def test_redis_keeps_accounts_out_of_rewritten_configuration(self) -> None:
        for node in USES[REDIS]:
            with self.subTest(node=node):
                lines = _lines(_render(REDIS, node))
                self.assertEqual([line for line in lines if line.startswith("aclfile ")],
                                 [f"aclfile {INVENTORY['REDIS_SECRETS_FILE']}.acl"])
                self.assertFalse([line for line in lines if line.startswith(("user ", "requirepass "))])

    def test_redis_binds_private_and_loopback_and_keeps_todays_settings(self) -> None:
        lines = _lines(_render(REDIS, "db1"))
        self.assertIn(f"bind {INVENTORY['DB1_PRIVATE_IP']} 127.0.0.1", lines)
        self.assertIn("notify-keyspace-events Ex", lines)
        self.assertIn("maxmemory-policy noeviction", lines)
        flags = _compose_redis_flags()
        self.assertEqual(flags.pop("requirepass")[:2], "${", "today's password comes from the env file")
        self.assertGreaterEqual(len(flags), 4)
        for name, value in flags.items():
            with self.subTest(flag=name):
                self.assertIn(f"{name} {value}", lines)
        self.assertEqual(lines[-1], f"include {INVENTORY['REDIS_SECRETS_FILE']}", "the secrets include is last")
        self.assertFalse([l for l in lines if l.startswith(("replicaof", "slaveof"))])

    def test_sentinel_watches_db1_with_quorum_2_on_all_three_voters(self) -> None:
        name = INVENTORY["REDIS_MASTER_NAME"]
        for node in USES[SENTINEL]:
            with self.subTest(node=node):
                lines = _lines(_render(SENTINEL, node))
                monitor = [l.split() for l in lines if l.startswith("sentinel monitor ")]
                self.assertEqual(monitor, [["sentinel", "monitor", name, INVENTORY["DB1_PRIVATE_IP"], "6379", "2"]])
                self.assertIn(f"bind {INVENTORY[node.upper() + '_PRIVATE_IP']} 127.0.0.1", lines)
                self.assertIn("port 26379", lines)
                self.assertEqual(lines[-1], f"include {INVENTORY['SENTINEL_SECRETS_FILE']}", "the secrets include is last")


class PairDifferenceTests(unittest.TestCase):
    """DB-1 and DB-2 differ only in their own name and address."""

    def _expected(self, pairs: list[str]) -> list[tuple[str, str]]:
        one, two = INVENTORY["DB1_PRIVATE_IP"], INVENTORY["DB2_PRIVATE_IP"]
        return [(line.format(ip=one, name="db1"), line.format(ip=two, name="db2")) for line in pairs]

    def test_db1_and_db2_differ_only_where_they_must(self) -> None:
        expected = {
            PATRONI: [
                "name: {name}",
                "listen: {ip}:8008",
                "connect_address: {ip}:8008",
                "listen: {ip}:5432",
                "connect_address: {ip}:5432",
            ],
            ETCD: [
                "name: {name}",
                "listen-peer-urls: http://{ip}:2380",
                "listen-client-urls: http://{ip}:2379,http://127.0.0.1:2379",
                "initial-advertise-peer-urls: http://{ip}:2380",
                "advertise-client-urls: http://{ip}:2379",
            ],
            REDIS: ["bind {ip} 127.0.0.1"],
            SENTINEL: ["bind {ip} 127.0.0.1"],
        }
        both = [t for t, nodes in USES.items() if "db1" in nodes and "db2" in nodes]
        self.assertEqual(sorted(both), sorted(expected))
        for template, lines in expected.items():
            with self.subTest(template=template):
                changed = _differing_lines(_render(template, "db1"), _render(template, "db2"))
                self.assertEqual(changed, self._expected(lines))


class PgbouncerTests(unittest.TestCase):
    def test_optional_file_parses_and_points_at_the_local_haproxy(self) -> None:
        text = _render(PGBOUNCER, "app1")
        self.assertIn("OFF at Level 1", text)
        parser = configparser.ConfigParser()
        parser.read_string(text)
        self.assertEqual(parser["databases"]["*"], "host=127.0.0.1 port=5432")
        section = parser["pgbouncer"]
        user_list = INVENTORY["PGBOUNCER_AUTH_FILE"]
        self.assertEqual(section["listen_addr"], "127.0.0.1")
        self.assertEqual(section["auth_file"], user_list)
        self.assertEqual(section["server_tls_sslmode"], "require")


class CheckSyntaxAndReadmeTests(unittest.TestCase):
    def _restart_redis(self, directory: Path) -> None:
        # Same throwaway files on both starts. Sentinel also asks Redis to
        # rewrite the file when the primary changes.
        path = directory / "redis.sock"
        for attempt in range(2):
            with self.subTest(start=attempt + 1):
                with subprocess.Popen(
                    ["redis-server", "redis.conf", "--port", "0", "--unixsocket", path.name,
                     "--pidfile", "redis.pid", "--supervised", "no", "--daemonize", "no"],
                    cwd=directory, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                ) as server:
                    try:
                        with socket.socket(socket.AF_UNIX) as client:
                            client.settimeout(3)
                            deadline = time.monotonic() + 6
                            while True:
                                self.assertIsNone(server.poll(), "Redis rejected the configuration")
                                try:
                                    client.connect(str(path))
                                    break
                                except (FileNotFoundError, ConnectionRefusedError):
                                    if time.monotonic() >= deadline:
                                        raise
                                    time.sleep(0.05)
                            with client.makefile("rb") as stream:
                                def request(command: str) -> bytes:
                                    client.sendall(command.encode("ascii") + b"\r\n")
                                    return stream.readline(512)

                                self.assertTrue(request("PING").startswith(b"-NOAUTH "))
                                login = f"AUTH {INVENTORY['REDIS_CHECK_USER']} syntax-check-only"
                                self.assertEqual(request(login), b"+OK\r\n")
                                self.assertEqual(request("PING"), b"+PONG\r\n")
                                self.assertTrue(request("SET blocked x").startswith(b"-NOPERM "))
                                self.assertEqual(request("AUTH syntax-check-only"), b"+OK\r\n")
                                self.assertEqual(request("CONFIG REWRITE"), b"+OK\r\n")
                    finally:
                        if server.poll() is None:
                            server.terminate()
                            try:
                                server.wait(timeout=5)
                            except subprocess.TimeoutExpired:
                                server.kill()
                                raise

    @unittest.skipUnless(
        os.name == "posix" and BASH and shutil.which("redis-server"),
        "requires native Redis and a POSIX shell",
    )
    def test_redis_syntax_check_keeps_both_data_directories_private(self) -> None:
        with tempfile.TemporaryDirectory(prefix="data check ") as folder:
            out = Path(folder)
            env = dict(os.environ, PYTHON=sys.executable, RENDER_PY=RENDER_PY.as_posix(),
                       INVENTORY=EXAMPLE.as_posix(), KEEP_DIR=folder)
            run = subprocess.run([BASH, CHECK_SH.as_posix()], capture_output=True, text=True, env=env, timeout=240)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            self.assertIn("OK: redis-server accepted", run.stdout)
            self.assertIn("OK: redis-sentinel accepted", run.stdout)
            (private,) = (out / "throwaway").glob("run.*")
            self.assertTrue(private.is_dir())
            self.assertEqual(private.stat().st_mode & 0o077, 0)
            for name in ("redis.conf", "sentinel.conf"):
                with self.subTest(file=name):
                    deployed = _lines((out / "db1" / name).read_text(encoding="utf-8"))
                    self.assertIn("dir /var/lib/redis", deployed)
                    trial = _lines((private / name).read_text(encoding="utf-8"))
                    (directive,) = [line for line in trial if line.startswith("dir ")]
                    # Sentinel can rewrite a relative directory as an absolute path.
                    location = directive.removeprefix("dir ").strip('"')
                    self.assertEqual((private / location).resolve(), private.resolve())
            self._restart_redis(private)

    def test_check_syntax_renders_the_same_servers_as_these_tests(self) -> None:
        match = re.search(r"^plan='\n(.*?)\n'$", CHECK_SH.read_text(encoding="utf-8"), re.S | re.M)
        self.assertIsNotNone(match, "plan block not found in check_syntax.sh")
        plan = {line.split()[0]: tuple(line.split()[1:]) for line in match.group(1).splitlines() if line.strip()}
        self.assertEqual(plan, USES)

    def test_readme_names_every_template_and_every_carried_flag(self) -> None:
        text = README.read_text(encoding="utf-8")
        for template in USES:
            self.assertIn(template, text)
        for name in list(_compose_postgres_flags()) + list(_compose_redis_flags()):
            with self.subTest(flag=name):
                self.assertIn(name, text)
        for name in _fragment_names(FRAGMENT):
            with self.subTest(name=name):
                self.assertIn(name, text)

    def test_repository_files_use_lf_line_endings(self) -> None:
        for path in [CHECK_SH, README, FRAGMENT] + [DATA / t for t in USES]:
            with self.subTest(file=path.name):
                self.assertNotIn(b"\r\n", path.read_bytes())

    @unittest.skipIf(BASH is None, "no POSIX bash on PATH (the System32 WSL launcher is not used)")
    def test_check_syntax_is_valid_bash_and_a_run_fails_nothing(self) -> None:
        syntax = subprocess.run([BASH, "-n", CHECK_SH.as_posix()], capture_output=True, text=True, timeout=60)
        self.assertEqual(syntax.returncode, 0, syntax.stderr)
        env = dict(os.environ, PYTHON=sys.executable, RENDER_PY=RENDER_PY.as_posix(), INVENTORY=EXAMPLE.as_posix())
        env.pop("KEEP_DIR", None)
        run = subprocess.run([BASH, CHECK_SH.as_posix()], capture_output=True, text=True, env=env, timeout=240)
        self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
        self.assertIn(f"OK: rendered {sum(len(n) for n in USES.values())} files", run.stdout)
        self.assertNotIn("FAIL:", run.stdout)
        self.assertIn("check_syntax: nothing failed", run.stdout)


if __name__ == "__main__":
    unittest.main()
