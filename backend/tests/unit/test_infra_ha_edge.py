"""Tests for the SIP edge pair's proxy configuration (``infra/ha/phone/edge``).

Light style: standard library only, never imports ``app``. Runs directly
(``python -I backend/tests/unit/test_infra_ha_edge.py``) and under pytest.
Loads ``infra/ha/render.py`` by path. ``assert_edge_config.sh`` runs through
Git Bash and the tests skip with a reason when no POSIX bash is found.

The checks on the static OpenSIPS file read its text: they guard the rules it
must keep, they do not prove that OpenSIPS accepts it. Only ``opensips -C`` on
a real install proves that.
"""
from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
HA = ROOT / "infra" / "ha"
EDGE = HA / "phone" / "edge"
INVENTORY = HA / "inventory.example"
FRAGMENT = INVENTORY / "20-edge.env"
RENDER_PY = HA / "render.py"
STATIC_CFG = EDGE / "opensips-edge.cfg"
ASSERT_SH = EDGE / "assert_edge_config.sh"
CANARY_CFG = ROOT / "telephony" / "opensips" / "conf" / "opensips.cfg"

# template -> where the start-up check finds the rendered file (relative to a
# folder that stands in for the server)
TEMPLATES = {
    "opensips-edge.defs.cfg.tmpl": "opensips-edge.defs.cfg",
    "dispatcher.list.tmpl": "dbtext/dispatcher",
    "address.list.tmpl": "dbtext/address",
    "rtpengine-edge.conf.tmpl": "rtpengine.conf",
}
EDGES = ("edge1", "edge2")


def _load_render():
    spec = importlib.util.spec_from_file_location("ha_render_for_edge_tests", RENDER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load_render()


def _inventory() -> dict[str, str]:
    return render.load_inventory(INVENTORY)


def _render(template: str, node: str) -> str:
    values = render.node_values(_inventory(), node)
    text = (EDGE / template).read_text(encoding="utf-8")
    return render.render_text(text, values, template_name=template)


def _code_lines(text: str) -> list[str]:
    """Lines OpenSIPS reads: not blank, not a comment."""
    return [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def _table_rows(text: str) -> list[dict[str, str]]:
    """Rows of a db_text table: first line is the header, ':' separates fields."""
    lines = [line for line in text.splitlines() if line.strip()]
    columns = [column.split("(", 1)[0] for column in lines[0].split()]
    rows = []
    for line in lines[1:]:
        fields = [field.replace("\\:", ":") for field in re.split(r"(?<!\\):", line)]
        rows.append(dict(zip(columns, fields, strict=True)))
    return rows


def _keyfile(text: str) -> dict[str, str]:
    values = {}
    for line in text.splitlines():
        if not line.strip() or line.lstrip().startswith("#") or line.lstrip().startswith("["):
            continue
        name, _, value = line.partition("=")
        values[name.strip()] = value.strip()
    return values


def _block(text: str, header: str) -> str:
    """The text of one route block, from its header to the next top-level block."""
    start = text.index(header)
    following = re.search(r"^(?:route|onreply_route|failure_route)\b", text[start + len(header):], re.MULTILINE)
    end = start + len(header) + following.start() if following else len(text)
    return text[start:end]


def _swap_edges(text: str, inventory: dict[str, str]) -> str:
    """Exchange every value that belongs to one edge with the other edge's."""
    pairs = {"edge1": "edge2", "edge2": "edge1"}
    for kind in ("PRIVATE", "PUBLIC"):
        one, two = inventory[f"EDGE1_{kind}_IP"], inventory[f"EDGE2_{kind}_IP"]
        pairs[one], pairs[two] = two, one
    pattern = re.compile(r"(?<![\w.])(" + "|".join(re.escape(key) for key in pairs) + r")(?!\w)")
    text = text.replace('"my_node_id", 1)', '"my_node_id", 2)')
    text = text.replace('node_id=2,', 'node_id=1,')
    return pattern.sub(lambda match: pairs[match.group(1)], text)


class RenderTests(unittest.TestCase):
    def test_every_template_renders_for_both_edges(self) -> None:
        for node in EDGES:
            for template in TEMPLATES:
                with self.subTest(node=node, template=template):
                    out = _render(template, node)
                    self.assertNotIn("${", out)
                    self.assertNotIn("CHANGE_ME", out)
                    self.assertTrue(out.endswith("\n"))

    def test_edge1_and_edge2_differ_only_in_their_own_address_and_name(self) -> None:
        inventory = _inventory()
        # template -> how many lines must differ between the two edges
        expected_differences = {
            "opensips-edge.defs.cfg.tmpl": 7,  # name, SIP and cluster sockets, probing and cluster parameters
            "dispatcher.list.tmpl": 0,
            "address.list.tmpl": 0,
            "rtpengine-edge.conf.tmpl": 2,  # title, interface line
        }
        for template, count in expected_differences.items():
            with self.subTest(template=template):
                one, two = _render(template, "edge1"), _render(template, "edge2")
                self.assertEqual(_swap_edges(one, inventory), two, "only edge-own values may differ")
                differing = [(a, b) for a, b in zip(one.splitlines(), two.splitlines(), strict=True) if a != b]
                self.assertEqual(len(differing), count, differing)
                for moving in ("PUBLIC_SIP_IP", "EDGE_PRIVATE_VIP", "ACTIVE_ASTERISK_IP"):
                    self.assertEqual(one.count(inventory[moving]), two.count(inventory[moving]), moving)

    def test_defs_file_binds_the_moving_addresses_and_its_own_probing_socket(self) -> None:
        inventory = _inventory()
        for node in EDGES:
            with self.subTest(node=node):
                values = render.node_values(inventory, node)
                code = _code_lines(_render("opensips-edge.defs.cfg.tmpl", node))
                self.assertIn(f"socket = udp:{inventory['PUBLIC_SIP_IP']}:5060", code)
                self.assertIn(f"socket = tcp:{inventory['PUBLIC_SIP_IP']}:5060", code)
                self.assertIn(f"socket = tcp:{inventory['EDGE_PRIVATE_VIP']}:5060", code)
                self.assertIn(f"socket = tcp:{values['NODE_PRIVATE_IP']}:5060", code)
                self.assertNotIn(f"socket = udp:{inventory['EDGE_PRIVATE_VIP']}:5060", code, "private side is TCP only")
                self.assertIn(f'modparam("dispatcher", "ds_probing_sock", "tcp:{values["NODE_PRIVATE_IP"]}:5060")', code)
                self.assertIn(f"    force_send_socket(\"tcp:{inventory['EDGE_PRIVATE_VIP']}:5060\");", code)
                self.assertIn(
                    f'append_hf("Contact: <sip:$tU@{inventory["PUBLIC_SIP_IP"]}:5060>\\r\\n");',
                    [line.strip() for line in code],
                )

    def test_registration_guard_uses_a_script_variable_for_both_modes(self) -> None:
        template = "opensips-edge.defs.cfg.tmpl"
        text = (EDGE / template).read_text(encoding="utf-8")
        for node in EDGES:
            for mode in ("edge", "asterisk"):
                with self.subTest(node=node, mode=mode):
                    values = render.node_values(_inventory(), node)
                    values["TELEPHONY_SIP_EDGE_REGISTRATION"] = mode
                    output = render.render_text(text, values, template_name=template)
                    code = [line.strip() for line in _code_lines(output) if "$" in line]
                    self.assertEqual(code, [
                        f'$var(registration_mode) = "{mode}";',
                        'if ($var(registration_mode) != "asterisk") {',
                        f'append_hf("Contact: <sip:$tU@{values["PUBLIC_SIP_IP"]}:5060>\\r\\n");',
                    ])
                    self.assertLess(output.index("return(-1);"), output.index('remove_hf("Contact");'))

    def test_dispatcher_has_one_destination_the_active_asterisk_over_tcp(self) -> None:
        inventory = _inventory()
        expected = f"sip:{inventory['ACTIVE_ASTERISK_IP']}:5060;transport=tcp"
        for node in EDGES:
            with self.subTest(node=node):
                rows = _table_rows(_render("dispatcher.list.tmpl", node))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]["destination"], expected)
                self.assertEqual(rows[0]["setid"], "1")
                self.assertEqual(rows[0]["socket"], "", "pings leave from the probing socket")
                defs = _render("opensips-edge.defs.cfg.tmpl", node)
                self.assertIn(f"# edge-check: active-asterisk {expected}\n", defs)
        self.assertIn("ds_select_dst(1, 4)", STATIC_CFG.read_text(encoding="utf-8"), "the edge selects set 1")

    def test_rtpengine_bridges_the_nodes_own_addresses_without_srtp(self) -> None:
        inventory = _inventory()
        fragment = render.load_inventory(FRAGMENT)
        for node in EDGES:
            with self.subTest(node=node):
                values = render.node_values(inventory, node)
                out = _render("rtpengine-edge.conf.tmpl", node)
                keys = _keyfile(out)
                self.assertIn("[rtpengine]\n", out)
                self.assertEqual(keys["interface"], f"pub/{values['NODE_PUBLIC_IP']};priv/{values['NODE_PRIVATE_IP']}")
                self.assertNotIn(inventory["PUBLIC_SIP_IP"], out, "audio uses the edge's own public address")
                self.assertFalse([key for key in keys if "srtp" in key or "dtls" in key], keys)
                self.assertNotIn("strict-source", keys)
                self.assertEqual(keys["endpoint-learning"], "heuristic")
                self.assertEqual(keys["listen-ng"], "127.0.0.1:2223")
                self.assertEqual(keys["port-min"], fragment["EDGE_RTP_MIN_PORT"])
                self.assertEqual(keys["port-max"], fragment["EDGE_RTP_MAX_PORT"])

    def test_allow_list_holds_the_sip_servers_and_no_catch_all(self) -> None:
        inventory = _inventory()
        for node in EDGES:
            with self.subTest(node=node):
                rows = _table_rows(_render("address.list.tmpl", node))
                self.assertEqual(
                    {row["ip"] for row in rows},
                    {inventory["SIP1_PRIVATE_IP"], inventory["SIP2_PRIVATE_IP"], inventory["ACTIVE_ASTERISK_IP"]},
                )
                for row in rows:
                    self.assertEqual((row["grp"], row["mask"], row["proto"]), ("1", "32", "tcp"), row)
                    self.assertTrue(row["context_info"].startswith("sip-server"), row)
                    self.assertFalse(row["ip"].startswith("127."), row)
                self.assertFalse([row for row in rows if row["grp"] == "2"], "carrier rows come from the carrier list")


class StaticConfigTests(unittest.TestCase):
    text = STATIC_CFG.read_text(encoding="utf-8")
    code = "\n".join(_code_lines(text))

    def test_static_file_has_no_placeholder_and_keeps_program_variables_readable(self) -> None:
        self.assertNotIn("${", self.text)
        self.assertNotIn("CHANGE_ME", self.text)
        self.assertIn("$var(side)", self.text)
        self.assertNotIn("$$", self.text)
        self.assertNotIn("#!", self.text, "no Kamailio preprocessor lines")
        self.assertIsNone(re.search(r"\$def\(|list_file|OPENSIPS_CANARY|\$si =~", self.text))

    def test_register_from_outside_is_refused(self) -> None:
        carrier = _block(self.text, "route[EDGE_FROM_CARRIER]")
        register = carrier.index('is_method("REGISTER")')
        refusal = carrier.index("sl_send_reply(403", register)
        self.assertLess(refusal, carrier.index("route(EDGE_START_CALL)"))
        self.assertLess(carrier.index("exit;", refusal), carrier.index("remove_hf("))
        stranger = _block(self.text, "route {")
        unknown = stranger[stranger.index('if ($var(side) == "none")'):stranger.index("mf_process_maxfwd_header")]
        self.assertIn("sl_send_reply(403", unknown)
        self.assertNotIn("t_relay", unknown)
        sip_server = _block(self.text, "route[EDGE_FROM_SIP_SERVER]")
        register = sip_server.index('is_method("REGISTER")')
        self.assertLess(sip_server.index("sl_send_reply(403", register), sip_server.index("t_relay"))
        self.assertIsNone(re.search(r'registrar\.so|\bsave\(', self.code))

    def test_qualification_discards_both_local_proxy_routes(self) -> None:
        private = _block(self.text, "route[EDGE_FROM_SIP_SERVER]")
        first = private[:private.index('if (is_method("REGISTER"))')]
        self.assertRegex(first, r'if \(is_method\("OPTIONS"\)\)\s*\{\s*remove_hf\("Route"\);\s*\}'
                         r'\s*else\s*\{\s*loose_route\(\);\s*\}')
        self.assertEqual(first.count("loose_route();"), 1)

    def test_out_of_dialog_carrier_requests_hide_the_private_via(self) -> None:
        private = _block(self.text, "route[EDGE_FROM_SIP_SERVER]")
        register = private[private.index('if (is_method("REGISTER"))'):private.index("if (is_myself")]
        qualify = private[private.index('if (is_method("OPTIONS"))', private.index("if (is_myself") + 1):]
        self.assertIn("route(EDGE_REGISTER_THROUGH)", register)
        self.assertIn('remove_hf("Contact");', qualify)
        for method, section in (("REGISTER", register), ("OPTIONS", qualify)):
            with self.subTest(method=method):
                self.assertRegex(section, r'route\(EDGE_SEND_CARRIER\);\s*if \(!topology_hiding\(\)\)\s*\{'
                                 r'\s*sl_send_reply\(500, "Topology Hiding Failed"\);\s*exit;\s*\}'
                                 r'\s*if \(!t_relay\(\)\)')
                self.assertNotIn("create_dialog()", section)

    def test_rate_limit_modules_load_with_the_canary_values(self) -> None:
        for line in (
            'loadmodule "pike.so"',
            'loadmodule "ratelimit.so"',
            'modparam("pike", "sampling_time_unit", 2)',
            'modparam("pike", "reqs_density_per_unit", 30)',
            'modparam("pike", "remove_latency", 120)',
            'modparam("ratelimit", "timer_interval", 5)',
            'rl_check("invite", 60, "TAILDROP")',
            'rl_check("register", 40, "TAILDROP")',
            'rl_check("subscribe", 40, "TAILDROP")',
            'rl_check("generic", 200, "TAILDROP")',
            "pike_check_req()",
        ):
            with self.subTest(line=line):
                self.assertIn(line, self.code)

    def test_edge_checks_registrations_before_the_shortest_supported_expiry(self) -> None:
        intervals = re.findall(r'modparam\("uac_registrant", "timer_interval", (\d+)\)', self.code)
        sizes = re.findall(r'modparam\("uac_registrant", "hash_size", (\d+)\)', self.code)
        self.assertEqual(len(intervals), 1)
        self.assertEqual(len(sizes), 1)
        lead = int(intervals[0])
        self.assertTrue(10 <= lead < 60)
        self.assertTrue(1 <= int(sizes[0]) <= 5)
        buckets = 1 << int(sizes[0])
        tick = lead // buckets
        self.assertGreaterEqual(tick, 1)
        self.assertLessEqual(tick * buckets, 10)
        self.assertGreaterEqual(lead - tick * buckets, 5, "leave time for the provider's reply")
        self.assertIn('modparam("uac_registrant", "enable_clustering", 1)', self.code)

    def test_registration_and_mapping_are_guarded(self) -> None:
        self.assertIn("# EDGE-HOOK: line-registration\n", self.text)
        self.assertIn("# EDGE-HOOK: registration-through-the-edge\n", self.text)
        self.assertIn("# EDGE-HOOK: trunk-identification\n", self.text)
        self.assertIn('loadmodule "uac_registrant.so"', self.code)
        self.assertIn('modparam("clusterer", "sharing_tag", "lines/1=backup")', self.code)
        self.assertIn('check_source_address(2, $avp(edge_line), "$rU")', self.code)
        self.assertIn('$rU = $(avp(edge_line){s.select,1,@});', self.code)
        self.assertIn('^carrier-[0-9a-f-]{36}@[0-9]{1,64}$', self.code)
        self.assertLess(self.code.index('remove_hf("X-Talky-Trunk-Id")'),
                        self.code.index('append_hf("X-Talky-Trunk-Id:'))
        self.assertIn('remove_hf("X-Talky-Trunk-Id");', self.code, "a carrier cannot bring its own")

    def test_admission_is_by_the_allow_list(self) -> None:
        for line in (
            'loadmodule "db_text.so"',
            'loadmodule "permissions.so"',
            'modparam("permissions", "db_url", "text:///etc/opensips/dbtext")',
            "check_source_address(1)",
            "check_source_address(2)",
        ):
            with self.subTest(line=line):
                self.assertIn(line, self.code)
        main = _block(self.text, "route {")
        self.assertLess(main.index("check_source_address(1)"), main.index("has_totag()"), "admission comes first")

    def test_a_listed_peer_cannot_relay_another_peers_dialog(self) -> None:
        initial = _block(self.text, "route[EDGE_START_CALL]")
        reply = _block(self.text, "onreply_route[EDGE_REPLY]")
        main = _block(self.text, "route {")
        follow = _block(self.text, "route[EDGE_IN_DIALOG]")
        check = _block(self.text, "route[EDGE_CHECK_PEER]")
        for field, value in (("caller_ip", "$si"), ("caller_tag", "$ft"), ("caller_side", "$var(side)")):
            self.assertIn(f"$dlg_val(edge_{field}) = {value};", initial)
        self.assertIn("$avp(edge_initial) = 1;", initial)
        self.assertLess(reply.index("$avp(edge_initial) == 1"), reply.index('$dlg_val(edge_callee_ip) = $si;'))
        self.assertLess(reply.index("$dlg_val(edge_callee_tag) = $tt;"), reply.index("has_body("))
        self.assertIn('t_check_status("1[0-9][0-9]|2[0-9][0-9]")', reply)
        self.assertIn('if (!load_dialog_ctx("$ci"))', check)
        self.assertEqual(check.count("unload_dialog_ctx();"), 1)
        self.assertNotRegex(check[check.index("$var(edge_leg) ="):check.index("unload_dialog_ctx();")],
                            r"\b(?:return|exit)\b")
        for peer, operator in (("caller", "=="), ("callee", "!=")):
            self.assertIn(f"$si == $dlg_val(edge_{peer}_ip)", check)
            self.assertIn(f"$ft == $dlg_val(edge_{peer}_tag)", check)
            self.assertIn(f"$var(side) {operator} $dlg_val(edge_caller_side)", check)
        self.assertIn('has_totag() || is_method("CANCEL")', main)
        self.assertLess(main.index("!route(EDGE_CHECK_PEER)"), main.index("route(EDGE_IN_DIALOG)"))
        self.assertLess(main.index("!route(EDGE_CHECK_PEER)"), main.index("t_check_trans()"))
        self.assertIn('$DLG_dir == NULL || $DLG_dir != $var(edge_leg)', follow)
        self.assertLess(follow.index("$DLG_dir == NULL"), follow.index("rtpengine_delete()"))
        self.assertLess(follow.index("$DLG_dir == NULL"), follow.index("t_relay()"))

    def test_local_relay_is_probed_again_after_a_late_start(self) -> None:
        self.assertIn('modparam("rtpengine", "rtpengine_sock", "udp:127.0.0.1:2223")', self.code)
        self.assertIn('modparam("rtpengine", "rtpengine_disable_tout", 2)', self.code)
        self.assertIn('modparam("rtpengine", "rtpengine_timer_interval", 1)', self.code)

    def test_audio_is_plain_rtp_and_calls_use_topology_hiding(self) -> None:
        self.assertIsNone(re.search(r"RTP/SAVP|DTLS=(?:passive|active)|SDES", self.code))
        calls = re.findall(r"rtpengine_(?:offer|answer)\(\"([^\"]*)\"\)", self.code)
        self.assertTrue(calls)
        self.assertEqual(len(calls), len(re.findall(r"rtpengine_(?:offer|answer)\(", self.code)), "every call passes flags")
        for flags in calls:
            with self.subTest(flags=flags):
                self.assertIn("RTP/AVP", flags)
                self.assertIn("strict-source", flags)
                self.assertIn("ICE=remove", flags)
        self.assertIn('modparam("tm", "onreply_avp_mode", 1)', self.code)
        self.assertIn('is_myself("$rd")', self.code)
        self.assertNotIn("direction=", self.code)
        self.assertIn("in-iface=pub out-iface=priv", self.code)
        self.assertIn("in-iface=priv out-iface=pub", self.code)
        for line in ("create_dialog()", "topology_hiding()", "topology_hiding_match()", 'remove_hf("Contact");'):
            with self.subTest(line=line):
                self.assertIn(line, self.code)

    def test_includes_the_defs_file_and_every_called_route_exists(self) -> None:
        self.assertIn('include_file "/etc/opensips/opensips-edge.defs.cfg"', self.code)
        defs = (EDGE / "opensips-edge.defs.cfg.tmpl").read_text(encoding="utf-8")
        defined = set(re.findall(r"^route\[(\w+)\]", self.text + defs, re.MULTILINE))
        called = set(re.findall(r"\broute\((\w+)\)", self.code))
        self.assertEqual(called - defined, set())
        self.assertLessEqual({"EDGE_SEND_PRIVATE", "EDGE_SEND_PUBLIC_UDP", "EDGE_SEND_PUBLIC_TCP"}, called)
        for kind, armed in (("onreply_route", r't_on_reply\("(\w+)"\)'), ("failure_route", r't_on_failure\("(\w+)"\)')):
            for name in set(re.findall(armed, self.code)):
                with self.subTest(route=name):
                    self.assertIn(f"{kind}[{name}]", self.text)

    def test_braces_and_parentheses_balance(self) -> None:
        for text in (self.code, "\n".join(_code_lines((EDGE / "opensips-edge.defs.cfg.tmpl").read_text(encoding="utf-8")))):
            self.assertEqual(text.count("{"), text.count("}"))
            self.assertEqual(text.count("("), text.count(")"))


class FragmentTests(unittest.TestCase):
    def test_fragment_repeats_no_name_from_the_other_fragments(self) -> None:
        own = set(render.load_inventory(FRAGMENT))
        others = [path for path in sorted(INVENTORY.glob("*.env")) if path != FRAGMENT]
        self.assertIn("00-servers.env", [path.name for path in others])
        for path in others:
            with self.subTest(fragment=path.name):
                self.assertEqual(own & set(render.load_inventory(path)), set())

    def test_every_fragment_name_is_used_and_valid(self) -> None:
        names = render.load_inventory(FRAGMENT)
        templates = "".join((EDGE / template).read_text(encoding="utf-8") for template in TEMPLATES)
        for name in names:
            with self.subTest(name=name):
                self.assertIn("${" + name + "}", templates)
        render.render_text("".join(f"${{{name}}}\n" for name in names), names, template_name="20-edge.env")
        self.assertLess(int(names["EDGE_RTP_MIN_PORT"]), int(names["EDGE_RTP_MAX_PORT"]))


def _real_bash() -> str | None:
    git_bash = Path("C:/Program Files/Git/bin/bash.exe")
    if git_bash.exists():
        return str(git_bash)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


BASH = _real_bash()


@unittest.skipIf(BASH is None, "no POSIX bash on PATH (the System32 WSL launcher is not used)")
class StartupCheckTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _install(self, node: str = "edge1") -> Path:
        """Render every template for one edge into a folder laid out like the server."""
        server = self.tmp / node
        (server / "dbtext").mkdir(parents=True)
        shutil.copyfile(STATIC_CFG, server / "opensips.cfg")
        for template, target in TEMPLATES.items():
            (server / target).write_text(_render(template, node), encoding="utf-8", newline="\n")
        return server

    def _run(self, server: Path, schema_dir: Path | None = None) -> subprocess.CompletedProcess:
        env = {key: value for key, value in os.environ.items() if not key.startswith("EDGE_")}
        env.update(
            EDGE_OPENSIPS_CFG=(server / "opensips.cfg").as_posix(),
            EDGE_DEFS_CFG=(server / "opensips-edge.defs.cfg").as_posix(),
            EDGE_DBTEXT_DIR=(server / "dbtext").as_posix(),
            EDGE_RTPENGINE_CONF=(server / "rtpengine.conf").as_posix(),
            EDGE_DBTEXT_SCHEMA_DIR=(schema_dir or self.tmp / "no-schema").as_posix(),
        )
        return subprocess.run([BASH, ASSERT_SH.as_posix()], capture_output=True, text=True, env=env, timeout=60)

    def _edit(self, path: Path, old: str, new: str) -> None:
        text = path.read_text(encoding="utf-8")
        self.assertIn(old, text)
        path.write_text(text.replace(old, new), encoding="utf-8", newline="\n")

    def _append(self, path: Path, text: str) -> None:
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(text)

    def test_script_parses(self) -> None:
        result = subprocess.run([BASH, "-n", ASSERT_SH.as_posix()], capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn(b"\r\n", ASSERT_SH.read_bytes(), "LF line endings")

    def test_passes_on_a_good_render_for_each_edge(self) -> None:
        for node in EDGES:
            with self.subTest(node=node):
                result = self._run(self._install(node))
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")
                self.assertIn("Edge configuration assertions PASSED.", result.stdout)
                self.assertIn("[WARN] no carrier (group 2)", result.stdout)

    def test_passes_with_carrier_rows_and_a_matching_schema(self) -> None:
        server = self._install()
        self._append(server / "dbtext" / "address", "100:2:192.0.2.50:32:0:any::carrier-example\n")
        schema = self.tmp / "schema"
        schema.mkdir()
        # Compare with the packaged OpenSIPS 3.6 definitions independently of the render.
        headers = {
            "dispatcher": (
                "id(int,auto) setid(int) destination(string) socket(string,null) state(int) "
                "probe_mode(int) weight(string) priority(int) attrs(string,null) description(string,null)"
            ),
            "address": (
                "id(int,auto) grp(int) ip(string) mask(int) port(int) proto(string) "
                "pattern(string,null) context_info(string,null)"
            ),
        }
        for table, header in headers.items():
            (schema / table).write_text(header + " \n", encoding="utf-8", newline="\n")
        result = self._run(server, schema)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertNotIn("[WARN]", result.stdout)
        self.assertIn("the address table header matches the installed OpenSIPS", result.stdout)

    def test_fails_on_each_broken_render(self) -> None:
        inventory = _inventory()
        active = inventory["ACTIVE_ASTERISK_IP"]
        canary_catch_all = (
            "1:1:10.0.0.0:8:0:any::sip-server-private-10\n"
            "2:1:172.16.0.0:12:0:any::sip-server-private-172\n"
            "3:1:192.168.0.0:16:0:any::sip-server-private-192\n"
            "4:1:100.64.0.0:10:0:any::sip-server-cgnat\n"
        )

        def two_destinations(server: Path) -> None:
            self._append(server / "dbtext" / "dispatcher", f"2:1:sip\\:{inventory['SIP1_PRIVATE_IP']}\\:5060;transport=tcp::0:0:1:0::second\n")

        def loopback_destination(server: Path) -> None:
            self._edit(server / "dbtext" / "dispatcher", f"sip\\:{active}\\:5060", "sip\\:127.0.0.1\\:5070")

        def udp_destination(server: Path) -> None:
            self._edit(server / "dbtext" / "dispatcher", "transport=tcp", "transport=udp")

        def force_srtp(server: Path) -> None:
            self._append(server / "rtpengine.conf", "force-srtp = true\n")

        def one_interface(server: Path) -> None:
            text = (server / "rtpengine.conf").read_text(encoding="utf-8")
            line = next(line for line in text.splitlines() if line.startswith("interface = "))
            self._edit(server / "rtpengine.conf", line, line.split(";")[0])

        def catch_all_allow_list(server: Path) -> None:
            path = server / "dbtext" / "address"
            header = path.read_text(encoding="utf-8").splitlines()[0]
            path.write_text(header + "\n" + canary_catch_all, encoding="utf-8", newline="\n")

        def loopback_on_allow_list(server: Path) -> None:
            self._append(server / "dbtext" / "address", "9:1:127.0.0.1:32:0:tcp::sip-server-loopback\n")

        def placeholder_left(server: Path) -> None:
            shutil.copyfile(EDGE / "dispatcher.list.tmpl", server / "dbtext" / "dispatcher")

        def canary_config(server: Path) -> None:
            shutil.copyfile(CANARY_CFG, server / "opensips.cfg")

        def allow_list_not_loaded(server: Path) -> None:
            self._edit(server / "opensips.cfg", 'loadmodule "permissions.so"\n', "")

        def srtp_offer(server: Path) -> None:
            self._edit(server / "opensips.cfg", "ICE=remove RTP/AVP", "ICE=remove DTLS=passive")

        cases = {
            "two dispatcher destinations": (two_destinations, "exactly one destination"),
            "loopback destination": (loopback_destination, "is loopback"),
            "UDP destination": (udp_destination, "is not over TCP"),
            "force-srtp present": (force_srtp, "force-srtp is set"),
            "one rtpengine interface": (one_interface, "exactly pub and priv"),
            "catch-all allow-list": (catch_all_allow_list, "admits a whole private network"),
            "loopback on the allow-list": (loopback_on_allow_list, "loopback is on the allow-list"),
            "placeholder left": (placeholder_left, "placeholder or CHANGE_ME is left"),
            "canary configuration installed": (canary_config, "source regex"),
            "allow-list not loaded": (allow_list_not_loaded, "does not load or use the allow-list"),
            "DTLS offer": (srtp_offer, "must not force SRTP or DTLS"),
        }
        good = self._install("edge1")
        self.assertEqual(self._run(good).returncode, 0, "the starting render must pass")
        for label, (breaker, message) in cases.items():
            with self.subTest(case=label):
                server = self.tmp / label.replace(" ", "-")
                shutil.copytree(good, server)
                breaker(server)
                result = self._run(server)
                self.assertEqual(result.returncode, 1, result.stdout)
                errors = [line for line in result.stderr.splitlines() if line.startswith("[ERROR]")]
                self.assertEqual(len(errors), 1, result.stderr)
                self.assertIn(message, errors[0])

    def test_media_contract_is_checked_before_startup(self) -> None:
        server = self._install()
        for old, new, message in (
            ("strict-source", "other", "strict-source"),
            ("in-iface=pub", "direction=pub", "media interface"),
            ("onreply_avp_mode", "other_mode", "transaction AVPs"),
        ):
            with self.subTest(old=old):
                shutil.copyfile(STATIC_CFG, server / "opensips.cfg")
                self._edit(server / "opensips.cfg", old, new)
                result = self._run(server)
                self.assertEqual(result.returncode, 1)
                self.assertIn(message, result.stderr)

    def test_fails_when_the_table_header_differs_from_the_installed_opensips(self) -> None:
        server = self._install()
        schema = self.tmp / "schema"
        schema.mkdir()
        (schema / "dispatcher").write_text("id(int,auto) setid(int) destination(string) flags(int)\n", encoding="utf-8")
        result = self._run(server, schema)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertIn("header differs from the installed OpenSIPS", result.stderr)


if __name__ == "__main__":
    unittest.main()
