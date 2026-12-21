"""Tests for the per-role firewall of the HA layout (``infra/ha/phone/firewall/``).

The values template is rendered for every server with ``infra/ha/render.py``
(loaded by path), then ``firewall-role.sh --dry-run`` runs under Git Bash with
a temporary role file (``TALKY_ROLE_FILE``) and stand-in firewall tools first
on PATH. The printed rules are parsed and compared with the role tables
written out below, a second statement of the same tables. Nothing here
applies a rule or calls a real firewall tool.

Light style: standard library only, never imports ``app``. Runs directly
(``python -I backend/tests/unit/test_infra_ha_firewall.py``) and under pytest.
``HA_FIREWALL_ROLE_SH`` may point the tests at another copy of the script
(with ``backend/deploy/roles/load-role.sh`` at the same relative place).
Skips the script tests when no POSIX bash is found.
"""
from __future__ import annotations

import importlib.util
import ipaddress
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
FIREWALL = ROOT / "infra" / "ha" / "phone" / "firewall"
SCRIPT = Path(os.environ.get("HA_FIREWALL_ROLE_SH", FIREWALL / "firewall-role.sh"))
TEMPLATE = FIREWALL / "firewall-values.env.tmpl"
RENDER_PY = Path(os.environ.get("HA_RENDER_PY", ROOT / "infra" / "ha" / "render.py"))
EXAMPLE = ROOT / "infra" / "ha" / "inventory.example"
FRAGMENT = EXAMPLE / "23-firewall.env"
TODAY_SCRIPT = ROOT / "scripts" / "firewall-setup.sh"

NODES = ("edge1", "edge2", "sip1", "sip2", "app1", "app2", "db1", "db2")
PEER = {"edge1": "edge2", "edge2": "edge1", "sip1": "sip2", "sip2": "sip1",
        "app1": "app2", "app2": "app1", "db1": "db2", "db2": "db1"}
RFC1918 = tuple(ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"))
UNRESTRICTED = {"any", "0.0.0.0/0", "::/0", "anywhere"}
# Every tool that could change a firewall. Each stand-in only writes a marker.
STUB_TOOLS = ("ufw", "iptables", "ip6tables", "iptables-restore", "iptables-save",
              "nft", "firewall-cmd", "systemd-run", "systemctl", "ip", "sudo")

# Ports the other templates of the layout fix; the values template writes them
# as text. Checked against those templates below.
SSH, SIP, ARI, HTTPS = "22", "5060", "8088", "443"
POSTGRES, PATRONI, REDIS, SENTINEL, ETCD_CLIENT, ETCD_PEER = "5432", "8008", "6379", "26379", "2379", "2380"
WITNESS = "app1"  # the third etcd and Sentinel vote
FIXED_IN_TEMPLATES = (
    ("infra/ha/data/etcd/etcd.conf.yml.tmpl", ("${NODE_PRIVATE_IP}:2380", "${NODE_PRIVATE_IP}:2379",
                                               "app1=http://${APP1_PRIVATE_IP}:2380")),
    ("infra/ha/data/patroni/patroni.yml.tmpl", ("listen: ${NODE_PRIVATE_IP}:8008", "listen: ${NODE_PRIVATE_IP}:5432")),
    ("infra/ha/data/redis/redis.conf.tmpl", ("port 6379",)),
    ("infra/ha/data/redis/sentinel.conf.tmpl", ("port 26379", "db1, db2 and app1")),
    ("infra/ha/phone/edge/opensips-edge.defs.cfg.tmpl", ("udp:${PUBLIC_SIP_IP}:5060", "tcp:${PUBLIC_SIP_IP}:5060",
                                                         "tcp:${EDGE_PRIVATE_VIP}:5060")),
    ("infra/ha/app/nginx/api.app-role.conf", ("listen 443 ssl proxy_protocol;",)),
)


def _load_render():
    spec = importlib.util.spec_from_file_location("ha_render_for_firewall_test", RENDER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load_render()
INVENTORY = render.load_inventory(EXAMPLE)


def _real_bash() -> str | None:
    git_bash = Path("C:/Program Files/Git/bin/bash.exe")
    if git_bash.exists():
        return str(git_bash)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


BASH = _real_bash()


def _fragment_names(path: Path) -> list[str]:
    names = []
    for raw in path.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            names.append(line.partition("=")[0].strip())
    return names


def _list(value: str) -> list[str]:
    return [item for item in re.split(r"[,\s]+", value) if item]


def _ip(name: str) -> str:
    return INVENTORY[name]


def _is_rfc1918(source: str) -> bool:
    net = ipaddress.ip_network(source, strict=True)
    return any(net.subnet_of(block) for block in RFC1918)


EDGE_RTP = f"{INVENTORY['EDGE_RTP_MIN_PORT']}:{INVENTORY['EDGE_RTP_MAX_PORT']}"
CARRIERS = _list(INVENTORY["FIREWALL_CARRIER_SIP_SOURCES"])
MEDIA = _list(INVENTORY["FIREWALL_CARRIER_MEDIA_SOURCES"])


# ── the role tables, written out independently of the script ───────────────
def expected_tables(node: str) -> tuple[set, set, set]:
    """(ufw allows, before.rules accepts, before.rules drops) for ``node``.

    A ufw allow is (interface or None, proto, source, port). A before.rules
    line is (interface or None, proto, source or None, destination or None, port or None).
    """
    v = INVENTORY
    role = node[:-1]
    pub, priv = v["PUBLIC_INTERFACE"], v["PRIVATE_INTERFACE"]
    me, peer = _ip(f"{node.upper()}_PRIVATE_IP"), _ip(f"{PEER[node].upper()}_PRIVATE_IP")
    ast_rtp, gw_rtp = v["FIREWALL_ASTERISK_RTP_PORTS"], v["FIREWALL_GATEWAY_RTP_PORTS"]
    sip_side = [_ip("SIP1_PRIVATE_IP"), _ip("SIP2_PRIVATE_IP"), _ip("ACTIVE_ASTERISK_IP")]
    edge_side = [_ip("EDGE1_PRIVATE_IP"), _ip("EDGE2_PRIVATE_IP"), _ip("EDGE_PRIVATE_VIP")]
    sips = [_ip("SIP1_PRIVATE_IP"), _ip("SIP2_PRIVATE_IP")]
    apps = [_ip("APP1_PRIVATE_IP"), _ip("APP2_PRIVATE_IP")]
    dbs = [_ip("DB1_PRIVATE_IP"), _ip("DB2_PRIVATE_IP")]
    witness = _ip(f"{WITNESS.upper()}_PRIVATE_IP")

    allows: set = {(None, "tcp", v["ADMIN_SOURCE_CIDR"], SSH)}

    def add(iface, proto, port, sources):
        allows.update((iface, proto, source, port) for source in sources)

    accepts: set = set()
    drops: set = set()
    if role in ("edge", "sip"):
        accepts.add((priv, "112", peer, me, None))
    if role == "edge":
        add(pub, "udp", SIP, CARRIERS)
        add(pub, "tcp", SIP, CARRIERS)
        add(pub, "udp", EDGE_RTP, MEDIA)
        add(priv, "tcp", SIP, sip_side)
        add(priv, "udp", EDGE_RTP, sip_side)
        add(priv, "tcp", v["FIREWALL_EDGE_MI_PORT"], sips)
        add(priv, "tcp", "5566", [peer])
        for proto in ("udp", "tcp"):
            accepts.update((pub, proto, c, None, SIP) for c in CARRIERS)
            drops.add((pub, proto, None, None, SIP))
        accepts.update((pub, "udp", m, None, EDGE_RTP) for m in MEDIA)
        drops.add((pub, "udp", None, None, EDGE_RTP))
        drops.add((None, "udp", None, None, SIP))  # the per-source cap
    elif role == "sip":
        add(priv, "tcp", SIP, edge_side)
        add(priv, "udp", ast_rtp, edge_side)
        add(priv, "tcp", ARI, apps)
        add(priv, "udp", ast_rtp, apps)
    elif role == "app":
        add(priv, "tcp", HTTPS, [v["LB_SOURCE_CIDR"]])
        add(priv, "tcp", v["APP_LB_HEALTH_PORT"], [v["LB_SOURCE_CIDR"]])
        add(priv, "tcp", v["APP_CALL_PRIVATE_PORT"], [peer])
        add(priv, "udp", gw_rtp, sip_side)
        if node == WITNESS:
            add(priv, "tcp", ETCD_CLIENT, dbs)
            add(priv, "tcp", ETCD_PEER, dbs)
            add(priv, "tcp", SENTINEL, dbs)
    elif role == "db":
        add(priv, "tcp", POSTGRES, apps + sips + [peer])
        add(priv, "tcp", PATRONI, apps + sips + [peer])
        add(priv, "tcp", REDIS, apps + sips + [peer])
        add(priv, "tcp", SENTINEL, [peer, witness])
        add(priv, "tcp", ETCD_CLIENT, [peer])
        add(priv, "tcp", ETCD_PEER, [peer, witness])
    return allows, accepts, drops


# ── parsing what the dry run printed ────────────────────────────────────────
UFW_ALLOW = re.compile(
    r"^ufw allow in (?:on (?P<iface>\S+) )?proto (?P<proto>tcp|udp) from (?P<src>\S+) "
    r"to any port (?P<port>\S+) comment (?P<comment>[a-z0-9-]+)$"
)
UFW_DEFAULT = re.compile(r"^ufw default (allow|deny|reject) (incoming|outgoing|routed)$")
BEFORE = re.compile(r"^before\.rules -A ufw-before-input (?P<body>.+) -j (?P<target>ACCEPT|DROP)$")


class Parsed:
    def __init__(self, text: str) -> None:
        self.lines = text.splitlines()
        self.allows: set = set()
        self.accepts: set = set()
        self.drops: set = set()
        self.defaults: list[str] = []
        self.unparsed: list[str] = []
        self.before_lines: list[str] = []
        for line in self.lines:
            if m := UFW_ALLOW.match(line):
                self.allows.add((m["iface"], m["proto"], m["src"], m["port"]))
            elif m := UFW_DEFAULT.match(line):
                self.defaults.append(f"{m[1]} {m[2]}")
            elif m := BEFORE.match(line):
                self.before_lines.append(line)
                tokens = m["body"].split()
                fields = {tok: tokens[i + 1] for i, tok in enumerate(tokens[:-1]) if tok in ("-i", "-p", "-s", "-d", "--dport")}
                if "!" in tokens:
                    self.unparsed.append(line)
                entry = (fields.get("-i"), fields.get("-p"), fields.get("-s"), fields.get("-d"), fields.get("--dport"))
                (self.accepts if m["target"] == "ACCEPT" else self.drops).add(entry)
            else:
                self.unparsed.append(line)

    def every_accept(self):
        """(where, iface, proto, source, port) of every rule that lets traffic in."""
        for iface, proto, src, port in self.allows:
            yield ("ufw", iface, proto, src, port)
        for iface, proto, src, _dst, port in self.accepts:
            yield ("before.rules", iface, proto, src, port)


@unittest.skipIf(BASH is None, "no POSIX bash on PATH (the System32 WSL launcher is not used)")
class FirewallScriptTestBase(unittest.TestCase):
    """Every test of the script runs with stand-in firewall tools first on PATH,
    and fails in tearDown if any of them was called."""

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.stubs = self.tmp / "stub-bin"
        self.stubs.mkdir()
        self.marker = self.tmp / "firewall-tool-was-called"
        for tool in STUB_TOOLS:
            stub = self.stubs / tool
            stub.write_text('#!/bin/sh\nprintf \'%s %s\\n\' "$0" "$*" >> "$FIREWALL_STUB_MARKER"\nexit 0\n',
                            encoding="utf-8", newline="\n")
            stub.chmod(0o755)

    def tearDown(self) -> None:
        try:
            self.assertNoToolCalled()
        finally:
            self._tmp.cleanup()

    def values_file(self, node: str, overrides: dict[str, str] | None = None) -> Path:
        values = render.node_values(INVENTORY, node)
        text = render.render_text(TEMPLATE.read_text(encoding="utf-8"), values, template_name=TEMPLATE.name)
        for name, value in (overrides or {}).items():
            text, count = re.subn(rf"(?m)^{name}=.*$", lambda _m: f"{name}={value}", text)
            self.assertEqual(count, 1, name)
        path = self.tmp / f"{node}-{len(list(self.tmp.iterdir()))}.env"
        path.write_text(text, encoding="utf-8", newline="\n")
        return path

    def role_file(self, roles: str | None) -> Path:
        path = self.tmp / f"role-{len(list(self.tmp.iterdir()))}.env"
        if roles is not None:
            path.write_text(f"TALKY_SERVER_ROLES={roles}\n", encoding="utf-8", newline="\n")
        return path

    def run_script(self, *args: str, role_file: Path, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith(("TALKY_", "FW_"))}
        env["TALKY_ROLE_FILE"] = role_file.as_posix()
        env["FIREWALL_STUB_MARKER"] = self.marker.as_posix()
        env["PATH"] = str(self.stubs) + os.pathsep + env.get("PATH", "")
        env.update(extra_env or {})
        return subprocess.run([BASH, SCRIPT.as_posix(), *args], capture_output=True, text=True, env=env, timeout=120)

    def dry_run(self, node: str, role: str | None = None, **kw) -> subprocess.CompletedProcess:
        role = role or node[:-1]
        role_file = kw.pop("role_file", None) or self.role_file(role)
        values = kw.pop("values", None) or self.values_file(node)
        return self.run_script("--role", role, "--values", values.as_posix(), "--dry-run", role_file=role_file, **kw)

    def parsed(self, node: str) -> Parsed:
        result = self.dry_run(node)
        self.assertEqual(result.returncode, 0, result.stderr)
        return Parsed(result.stdout)

    def assertNoToolCalled(self) -> None:
        called = self.marker.read_text(encoding="utf-8") if self.marker.exists() else ""
        self.assertEqual(called, "", "a firewall tool (stand-in) was called")

    def assertRefused(self, result: subprocess.CompletedProcess, words: str) -> None:
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("refused", result.stderr)
        self.assertIn(words, result.stderr)
        self.assertEqual(result.stdout, "")
        self.assertNoToolCalled()


class ValuesTemplateTests(unittest.TestCase):
    def test_values_template_renders_for_all_eight_nodes(self) -> None:
        template = TEMPLATE.read_text(encoding="utf-8")
        for node in NODES:
            with self.subTest(node=node):
                text = render.render_text(template, render.node_values(INVENTORY, node), template_name=TEMPLATE.name)
                self.assertIn(f"FW_NODE_NAME={node}\n", text)
                self.assertNotIn("${", text)

    def test_fragment_repeats_no_name_of_the_other_fragments(self) -> None:
        mine = _fragment_names(FRAGMENT)
        self.assertEqual(len(mine), len(set(mine)), "a name is repeated inside the fragment")
        others = sorted(p for p in EXAMPLE.glob("*.env") if p.name != FRAGMENT.name)
        self.assertTrue(any(p.name == "00-servers.env" for p in others))
        for other in others:
            with self.subTest(fragment=other.name):
                self.assertEqual(sorted(set(mine) & set(_fragment_names(other))), [])

    def test_every_fragment_name_is_used_by_the_values_template(self) -> None:
        template = TEMPLATE.read_text(encoding="utf-8")
        unused = [n for n in _fragment_names(FRAGMENT) if "${" + n + "}" not in template]
        self.assertEqual(unused, [])

    def test_example_carriers_are_documentation_addresses(self) -> None:
        doc = ipaddress.ip_network("192.0.2.0/24")
        for item in CARRIERS + MEDIA:
            self.assertTrue(ipaddress.ip_network(item).subnet_of(doc), item)

    def test_fixed_ports_match_the_templates_that_fix_them(self) -> None:
        values = render.render_text(TEMPLATE.read_text(encoding="utf-8"), render.node_values(INVENTORY, "db1"))
        written = dict(line.split("=", 1) for line in values.splitlines() if line.startswith("FW_"))
        self.assertEqual(
            {k: written[k] for k in ("FW_SSH_PORT", "FW_SIP_PORT", "FW_ARI_PORT", "FW_HTTPS_PORT", "FW_POSTGRES_PORT",
                                     "FW_PATRONI_PORT", "FW_REDIS_PORT", "FW_SENTINEL_PORT", "FW_ETCD_CLIENT_PORT",
                                     "FW_ETCD_PEER_PORT", "FW_QUORUM_WITNESS_NODE", "FW_EDGE_RTP_PORTS")},
            {"FW_SSH_PORT": SSH, "FW_SIP_PORT": SIP, "FW_ARI_PORT": ARI, "FW_HTTPS_PORT": HTTPS,
             "FW_POSTGRES_PORT": POSTGRES, "FW_PATRONI_PORT": PATRONI, "FW_REDIS_PORT": REDIS,
             "FW_SENTINEL_PORT": SENTINEL, "FW_ETCD_CLIENT_PORT": ETCD_CLIENT, "FW_ETCD_PEER_PORT": ETCD_PEER,
             "FW_QUORUM_WITNESS_NODE": WITNESS, "FW_EDGE_RTP_PORTS": EDGE_RTP},
        )
        for relative, needles in FIXED_IN_TEMPLATES:
            path = ROOT / relative
            with self.subTest(template=relative):
                if not path.exists():
                    self.skipTest(f"{relative} is not in this tree")
                text = path.read_text(encoding="utf-8")
                for needle in needles:
                    self.assertIn(needle, text)


class DryRunTableTests(FirewallScriptTestBase):
    _cache: dict[str, Parsed] = {}

    def parsed(self, node: str) -> Parsed:
        # One dry run per server for the whole class (Git Bash starts slowly);
        # the test that runs it checks the stand-in tools in its tearDown.
        if node not in self._cache:
            self._cache[node] = super().parsed(node)
        return self._cache[node]

    def test_each_server_gets_exactly_its_role_table(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                parsed = self.parsed(node)
                self.assertEqual(parsed.unparsed, [])
                allows, accepts, drops = expected_tables(node)
                self.assertEqual(parsed.allows - allows, set(), "rules beyond the table")
                self.assertEqual(allows - parsed.allows, set(), "table lines missing")
                self.assertEqual(parsed.accepts, accepts)
                self.assertEqual(parsed.drops, drops)
                self.assertEqual(parsed.defaults, ["deny incoming", "allow outgoing"])
        self.assertNoToolCalled()

    def test_nothing_opens_a_port_to_the_internet_beyond_the_allow_list(self) -> None:
        v = INVENTORY
        # The only internet sources any rule may name, and where.
        internet_ok = {("edge", v["PUBLIC_INTERFACE"], proto, src, SIP) for proto in ("udp", "tcp") for src in CARRIERS}
        internet_ok |= {("edge", v["PUBLIC_INTERFACE"], "udp", src, EDGE_RTP) for src in MEDIA}
        ssh = (None, "tcp", v["ADMIN_SOURCE_CIDR"], SSH)
        for node in NODES:
            role = node[:-1]
            parsed = self.parsed(node)
            for where, iface, proto, src, port in parsed.every_accept():
                with self.subTest(node=node, rule=(where, iface, proto, src, port)):
                    self.assertIsNotNone(src, "an accept without a source")
                    self.assertNotIn(src, UNRESTRICTED)
                    if (iface, proto, src, port) == ssh:
                        continue
                    if _is_rfc1918(src):
                        self.assertEqual(iface, v["PRIVATE_INTERFACE"], "private sources only on the private network")
                        continue
                    self.assertIn((role, iface, proto, src, port), internet_ok)

    def test_binary_cluster_port_accepts_tcp_only_from_the_other_edge(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                rules = [
                    (iface, proto, src)
                    for _, iface, proto, src, port in self.parsed(node).every_accept()
                    if port == "5566"
                ]
                if node in ("edge1", "edge2"):
                    peer = _ip("EDGE2_PRIVATE_IP" if node == "edge1" else "EDGE1_PRIVATE_IP")
                    self.assertEqual(rules, [(INVENTORY["PRIVATE_INTERFACE"], "tcp", peer)])
                else:
                    self.assertEqual(rules, [])

    def test_edge_takes_sip_only_from_carriers_and_the_sip_servers(self) -> None:
        v = INVENTORY
        carriers = set(CARRIERS)
        sip_pair = {_ip("SIP1_PRIVATE_IP"), _ip("SIP2_PRIVATE_IP"), _ip("ACTIVE_ASTERISK_IP")}
        for node in ("edge1", "edge2"):
            parsed = self.parsed(node)
            sip = [(i, p, s) for (_w, i, p, s, port) in parsed.every_accept() if port == SIP]
            self.assertTrue(sip)
            for iface, _proto, src in sip:
                if src in carriers:
                    self.assertEqual(iface, v["PUBLIC_INTERFACE"])
                else:
                    self.assertIn(src, sip_pair)
                    self.assertEqual(iface, v["PRIVATE_INTERFACE"])
            self.assertEqual({s for (i, _p, s) in sip if i == v["PUBLIC_INTERFACE"]}, carriers)
            mi = {s for (_w, _i, _p, s, port) in parsed.every_accept() if port == v["FIREWALL_EDGE_MI_PORT"]}
            self.assertEqual(mi, {_ip("SIP1_PRIVATE_IP"), _ip("SIP2_PRIVATE_IP")})

    def test_edge_keeps_today_s_per_source_sip_limit_word_for_word(self) -> None:
        source = TODAY_SCRIPT.read_text(encoding="utf-8")
        line = next(l for l in source.splitlines() if "--hashlimit-name talky_sip" in l)
        expr = line.split("print ", 1)[1].strip()
        today = (expr.replace('" chain "', "ufw-before-input").replace('" rate "', INVENTORY["FIREWALL_SIP_RATE"])
                 .replace('" burst "', INVENTORY["FIREWALL_SIP_BURST"]).strip('"'))
        self.assertTrue(today.startswith("-A ufw-before-input -p udp --dport 5060 -m hashlimit"), today)
        for node in ("edge1", "edge2"):
            self.assertIn(f"before.rules {today}", self.parsed(node).lines)
        for node in ("sip1", "app1", "db1"):
            self.assertFalse(any("hashlimit" in l for l in self.parsed(node).lines), node)

    def test_sip_role_opens_ari_only_to_the_two_application_servers(self) -> None:
        apps = {_ip("APP1_PRIVATE_IP"), _ip("APP2_PRIVATE_IP")}
        for node in ("sip1", "sip2"):
            ari = [(i, p, s) for (_w, i, p, s, port) in self.parsed(node).every_accept() if port == ARI]
            self.assertEqual({s for (_i, _p, s) in ari}, apps)
            self.assertEqual(len(ari), 2)
            self.assertEqual({(i, p) for (i, p, _s) in ari}, {(INVENTORY["PRIVATE_INTERFACE"], "tcp")})
        for node in ("edge1", "app1", "db1"):
            ports = {port for (*_x, port) in self.parsed(node).every_accept()}
            self.assertNotIn(ARI, ports, node)

    def test_vrrp_only_from_the_peer_of_the_same_pair(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                parsed = self.parsed(node)
                vrrp = [a for a in parsed.accepts if a[1] == "112"]
                if node[:-1] in ("edge", "sip"):
                    peer = _ip(f"{PEER[node].upper()}_PRIVATE_IP")
                    me = _ip(f"{node.upper()}_PRIVATE_IP")
                    self.assertEqual(vrrp, [(INVENTORY["PRIVATE_INTERFACE"], "112", peer, me, None)])
                else:
                    self.assertEqual(vrrp, [])
                self.assertFalse(any("vrrp" in line.lower() for line in parsed.lines if line.startswith("ufw ")))

    def test_database_ports_only_from_the_private_addresses_that_need_them(self) -> None:
        v = INVENTORY
        apps = {_ip("APP1_PRIVATE_IP"), _ip("APP2_PRIVATE_IP")}
        sips = {_ip("SIP1_PRIVATE_IP"), _ip("SIP2_PRIVATE_IP")}
        edges = {_ip("EDGE1_PRIVATE_IP"), _ip("EDGE2_PRIVATE_IP"), _ip("EDGE_PRIVATE_VIP")}
        witness = _ip(f"{WITNESS.upper()}_PRIVATE_IP")
        for node in ("db1", "db2"):
            peer = _ip(f"{PEER[node].upper()}_PRIVATE_IP")
            by_port: dict[str, set] = {}
            for _w, iface, _p, src, port in self.parsed(node).every_accept():
                if port == SSH:
                    continue
                self.assertTrue(_is_rfc1918(src), src)
                self.assertEqual(iface, v["PRIVATE_INTERFACE"])
                self.assertNotIn(src, edges)
                self.assertNotEqual(src, v["LB_SOURCE_CIDR"])
                by_port.setdefault(port, set()).add(src)
            self.assertEqual(by_port, {
                POSTGRES: apps | sips | {peer},
                PATRONI: apps | sips | {peer},
                REDIS: apps | sips | {peer},
                SENTINEL: {peer, witness},
                ETCD_CLIENT: {peer},
                ETCD_PEER: {peer, witness},
            })

    def test_only_the_witness_application_server_opens_etcd_and_sentinel(self) -> None:
        quorum = {ETCD_CLIENT, ETCD_PEER, SENTINEL}
        dbs = {_ip("DB1_PRIVATE_IP"), _ip("DB2_PRIVATE_IP")}
        for node in ("app1", "app2"):
            opened = {(s, port) for (_w, _i, _p, s, port) in self.parsed(node).every_accept() if port in quorum}
            if node == WITNESS:
                self.assertEqual(opened, {(s, p) for s in dbs for p in quorum})
            else:
                self.assertEqual(opened, set())

    def test_application_server_takes_https_only_from_the_load_balancer(self) -> None:
        v = INVENTORY
        for node in ("app1", "app2"):
            https = {(i, s) for (_w, i, _p, s, port) in self.parsed(node).every_accept() if port == HTTPS}
            self.assertEqual(https, {(v["PRIVATE_INTERFACE"], v["LB_SOURCE_CIDR"])})
            self.assertNotIn("80", {port for (*_x, port) in self.parsed(node).every_accept()})

    def test_output_is_stable_and_does_not_depend_on_the_role_file(self) -> None:
        values = self.values_file("edge1")
        first = self.dry_run("edge1", values=values)
        second = self.dry_run("edge1", values=values, role_file=self.role_file("sip"))
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(first.stdout, second.stdout)
        self.assertTrue(first.stdout.endswith("\n"))
        self.assertNoToolCalled()


class DryRunSafetyTests(FirewallScriptTestBase):
    def test_the_stand_in_tools_would_catch_a_call(self) -> None:
        # Proves the marker check below is not empty: a call does leave a mark.
        env = {k: v for k, v in os.environ.items() if not k.startswith("TALKY_")}
        env["FIREWALL_STUB_MARKER"] = self.marker.as_posix()
        env["PATH"] = str(self.stubs) + os.pathsep + env.get("PATH", "")
        subprocess.run([BASH, "-c", "ufw status"], env=env, capture_output=True, timeout=60, check=True)
        self.assertTrue(self.marker.exists())
        self.marker.unlink()

    def test_dry_run_calls_no_firewall_tool(self) -> None:
        for node in ("edge1", "sip2", "app1", "db2"):
            result = self.dry_run(node)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("nothing was changed", result.stderr)
        self.assertNoToolCalled()

    def test_refused_without_a_role_file(self) -> None:
        missing = self.role_file(None)
        self.assertFalse(missing.exists())
        values = self.values_file("edge1")
        for extra in ((), ("--dry-run",)):
            with self.subTest(extra=extra):
                result = self.run_script("--role", "edge", "--values", values.as_posix(), *extra, role_file=missing)
                self.assertRefused(result, "no role file")
        self.assertRefused(self.run_script("--confirm", role_file=missing), "no role file")

    def test_refused_when_the_role_file_names_all(self) -> None:
        values = self.values_file("edge1")
        commented = self.tmp / "commented.env"
        commented.write_text("# TALKY_SERVER_ROLES=all\n", encoding="utf-8", newline="\n")
        for role_file in (self.role_file("all"), commented):
            for extra in ((), ("--dry-run",)):
                with self.subTest(role_file=role_file.name, extra=extra):
                    result = self.run_script("--role", "edge", "--values", values.as_posix(), *extra, role_file=role_file)
                    self.assertRefused(result, "names the role all")

    def test_a_role_that_does_not_match_the_server_is_refused_unless_dry_run(self) -> None:
        values = self.values_file("sip1")
        app_server = self.role_file("app")
        result = self.run_script("--role", "sip", "--values", values.as_posix(), role_file=app_server)
        self.assertRefused(result, "does not match this server's role settings")
        allowed = self.run_script("--role", "sip", "--values", values.as_posix(), "--dry-run", role_file=app_server)
        self.assertEqual(allowed.returncode, 0, allowed.stderr)
        self.assertIn(f"port {ARI} ", allowed.stdout)
        self.assertNoToolCalled()

    def test_a_server_with_several_roles_is_refused_outside_dry_run(self) -> None:
        values = self.values_file("sip1")
        result = self.run_script("--role", "sip", "--values", values.as_posix(), role_file=self.role_file("sip app"))
        self.assertRefused(result, "does not match")

    def test_a_real_run_without_root_stops_before_any_tool(self) -> None:
        euid = subprocess.run([BASH, "-c", "printf %s $EUID"], capture_output=True, text=True, timeout=60).stdout
        if euid == "0":
            self.skipTest("bash runs as root here")
        values = self.values_file("db1")
        result = self.run_script("--role", "db", "--values", values.as_posix(), role_file=self.role_file("db"))
        self.assertRefused(result, "must run as root")

    def test_values_for_another_role_are_refused(self) -> None:
        result = self.dry_run("edge1", role="sip")
        self.assertRefused(result, "is for edge1, a server of role edge, not sip")

    def test_internet_wide_or_private_carrier_entries_are_refused(self) -> None:
        cases = {
            "0.0.0.0/0": "wider than",
            "192.0.2.64/28,198.0.0.0/8": "wider than",
            "10.10.1.0/24": "not an internet address",
            "192.0.2.65/28": "host bits zero",
            "any": "not an IPv4 address",
            "": "missing or empty",
            ",": "lists no address",
        }
        for value, words in cases.items():
            for name in ("FW_CARRIER_SIP_SOURCES", "FW_CARRIER_MEDIA_SOURCES"):
                with self.subTest(name=name, value=value):
                    result = self.dry_run("edge1", values=self.values_file("edge1", {name: value}))
                    self.assertRefused(result, words)

    def test_a_public_address_in_a_private_place_is_refused(self) -> None:
        for name, value in (("FW_DB1_PRIVATE_IP", "192.0.2.41"), ("FW_LB_SOURCE_CIDR", "0.0.0.0/0"),
                            ("FW_ADMIN_SOURCE_CIDR", "0.0.0.0/0"), ("FW_APP2_PRIVATE_IP", "10.10.1.032")):
            with self.subTest(name=name):
                result = self.dry_run("db1", values=self.values_file("db1", {name: value}))
                self.assertRefused(result, name)

    def test_values_file_text_is_never_run(self) -> None:
        trap = self.tmp / "ran"
        for line in (f"FW_SSH_PORT=$(touch '{trap.as_posix()}')", f"touch '{trap.as_posix()}'", "FW_UNKNOWN=1"):
            with self.subTest(line=line):
                values = self.values_file("app2")
                text = values.read_text(encoding="utf-8")
                if line.startswith("FW_SSH_PORT="):
                    text = re.sub(r"(?m)^FW_SSH_PORT=.*$", lambda _m: line, text)
                else:
                    text += line + "\n"
                values.write_text(text, encoding="utf-8", newline="\n")
                result = self.dry_run("app2", values=values)
                self.assertRefused(result, "")
                self.assertFalse(trap.exists())

    def test_bad_command_lines_exit_2(self) -> None:
        role_file = self.role_file("edge")
        for args in (("--role", "all", "--values", "x", "--dry-run"), ("--dry-run",), ("--confirm", "--role", "edge"),
                     ("--bogus",)):
            with self.subTest(args=args):
                result = self.run_script(*args, role_file=role_file)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("usage:", result.stderr)
        self.assertNoToolCalled()

    def test_script_passes_bash_syntax_check(self) -> None:
        result = subprocess.run([BASH, "-n", SCRIPT.as_posix()], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
