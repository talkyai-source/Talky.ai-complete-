"""Tests for the keepalived configuration of the two moving addresses
(``infra/ha/phone/keepalived/``): the edge pair's public SIP address plus
private edge address, and the Asterisk pair's active-Asterisk address.

Light style: standard library only, never imports ``app``. Runs directly
(``python -I backend/tests/unit/test_infra_ha_keepalived.py``) and under
pytest. ``HA_RENDER_PY`` may point the tests at another copy of the renderer,
``HA_KEEPALIVED_DIR`` at another copy of the keepalived folder (to show a test
failing against a broken copy). The shell tests run the four scripts with a
POSIX bash and stub commands; they skip when no such bash is found.
"""
from __future__ import annotations

import importlib.util
import json
import os
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RENDER_PY = Path(os.environ.get("HA_RENDER_PY", ROOT / "infra" / "ha" / "render.py"))
KEEPALIVED = Path(os.environ.get("HA_KEEPALIVED_DIR", ROOT / "infra" / "ha" / "phone" / "keepalived"))
EXAMPLE = ROOT / "infra" / "ha" / "inventory.example"
FRAGMENT = EXAMPLE / "22-keepalived.env"

INSTALL_DIR = "/etc/keepalived/talky/"
SCRIPTS = ("check_edge.sh", "check_asterisk.sh", "notify_edge.sh", "notify_sip.sh")
FRAGMENT_NAMES = (
    "EDGE_PUBLIC_VRID",
    "EDGE_PRIVATE_VRID",
    "SIP_VRID",
    "KEEPALIVED_PRIORITY",
    "ASTERISK_EDGE_TRANSPORT",
    "SIP_RECONCILE_STAMP_FILE",
    "EDGE_KEEPALIVED_STATE_FILE",
    "SIP_KEEPALIVED_STATE_FILE",
)
PAIRS = {"edge.conf.tmpl": ("edge1", "edge2"), "sip.conf.tmpl": ("sip1", "sip2")}
# keepalived keywords that would carry a shared VRRP value into a rendered file.
SHARED_VALUE_WORDS = re.compile(r"\bauth_(?:pass|type)\b|^\s*authentication\b", re.MULTILINE)


def _load_render():
    spec = importlib.util.spec_from_file_location("ha_render_for_keepalived", RENDER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load_render()


def _inventory() -> dict[str, str]:
    return render.load_inventory(EXAMPLE)


def _render(template: str, node: str, **overrides: str) -> str:
    values = render.node_values(_inventory(), node)
    values.update(overrides)
    text = (KEEPALIVED / template).read_text(encoding="utf-8")
    return render.render_text(text, values, template_name=template)


# --- a small keepalived configuration reader --------------------------------

class Block:
    """One configuration line: its words, and the lines inside its braces."""

    def __init__(self, words: list[str]) -> None:
        self.words = words
        self.children: list[Block] = []

    def all(self, keyword: str) -> list["Block"]:
        return [child for child in self.children if child.words[0] == keyword]

    def one(self, keyword: str) -> "Block":
        found = self.all(keyword)
        if len(found) != 1:
            raise AssertionError(f"expected one {keyword!r} in {self.words}, found {len(found)}")
        return found[0]

    def value(self, keyword: str) -> list[str]:
        return self.one(keyword).words[1:]

    def has(self, keyword: str) -> bool:
        return bool(self.all(keyword))

    def items(self, keyword: str) -> list[list[str]]:
        """The lines inside a block such as ``unicast_peer { ... }``."""
        return [child.words for child in self.one(keyword).children]


def parse(text: str) -> Block:
    root = Block(["<root>"])
    stack = [root]
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        if line == "}":
            stack.pop()
            if not stack:
                raise AssertionError(f"line {number}: closing brace without an opening one")
            continue
        opens = line.endswith("{")
        if opens:
            line = line[:-1].strip()
        if "{" in line or "}" in line:
            raise AssertionError(f"line {number}: one item per line is expected: {raw!r}")
        block = Block(shlex.split(line))
        stack[-1].children.append(block)
        if opens:
            stack.append(block)
    if len(stack) != 1:
        raise AssertionError("unclosed brace")
    return root


def _addresses(values: dict[str, str]) -> dict[str, str]:
    """Own and peer addresses of one node, as the renderer names them."""
    return {name: values[name] for name in ("NODE_PRIVATE_IP", "PEER_PRIVATE_IP", "NODE_PUBLIC_IP", "PEER_PUBLIC_IP") if name in values}


def _normalise(line: str, addresses: dict[str, str]) -> str:
    for name, address in addresses.items():
        line = re.sub(rf"(?<![\d.]){re.escape(address)}(?![\d])", f"<{name}>", line)
    return line


# --- inventory fragment ------------------------------------------------------

class FragmentTests(unittest.TestCase):
    def test_fragment_holds_exactly_its_documented_names(self) -> None:
        self.assertEqual(sorted(render.load_inventory(FRAGMENT)), sorted(FRAGMENT_NAMES))

    def test_fragment_repeats_no_name_of_another_fragment_present(self) -> None:
        mine = set(render.load_inventory(FRAGMENT))
        others = [path for path in sorted(EXAMPLE.glob("*.env")) if path.name != FRAGMENT.name]
        self.assertIn("00-servers.env", [path.name for path in others])
        for other in others:
            with self.subTest(fragment=other.name):
                self.assertEqual(sorted(mine & set(render.load_inventory(other))), [])

    def test_fragment_values_are_usable(self) -> None:
        values = render.load_inventory(FRAGMENT)
        vrids = [int(values[name]) for name in ("EDGE_PUBLIC_VRID", "EDGE_PRIVATE_VRID", "SIP_VRID")]
        self.assertTrue(all(1 <= vrid <= 255 for vrid in vrids), vrids)
        self.assertEqual(len(set(vrids)), 3, "the three VRRP ids share one network and must differ")
        self.assertTrue(1 <= int(values["KEEPALIVED_PRIORITY"]) <= 254)
        self.assertRegex(values["ASTERISK_EDGE_TRANSPORT"], r"\A[A-Za-z0-9_.-]+\Z")
        for name in ("SIP_RECONCILE_STAMP_FILE", "EDGE_KEEPALIVED_STATE_FILE", "SIP_KEEPALIVED_STATE_FILE"):
            self.assertRegex(values[name], r"\A/[A-Za-z0-9_./-]+\Z", name)
        self.assertNotEqual(values["EDGE_KEEPALIVED_STATE_FILE"], values["SIP_KEEPALIVED_STATE_FILE"])
        self.assertNotIn("CHANGE_ME", values.values())


# --- rendered configuration --------------------------------------------------

class RenderTests(unittest.TestCase):
    def test_both_templates_render_for_both_nodes_of_their_pair(self) -> None:
        for template, nodes in PAIRS.items():
            for node in nodes:
                with self.subTest(template=template, node=node):
                    self.assertTrue(parse(_render(template, node)).all("vrrp_instance"))

    def test_each_instance_peers_with_its_partner_only_and_never_preempts(self) -> None:
        inventory = _inventory()
        for template, nodes in PAIRS.items():
            for node in nodes:
                values = render.node_values(inventory, node)
                instances = parse(_render(template, node)).all("vrrp_instance")
                for instance in instances:
                    with self.subTest(template=template, node=node, instance=instance.words[1]):
                        self.assertEqual(instance.value("unicast_src_ip"), [values["NODE_PRIVATE_IP"]])
                        self.assertEqual(instance.items("unicast_peer"), [[values["PEER_PRIVATE_IP"]]])
                        self.assertTrue(instance.has("check_unicast_src"), "adverts from any other source are dropped")
                        self.assertTrue(instance.has("nopreempt"))
                        self.assertEqual(instance.value("state"), ["BACKUP"], "nopreempt works only from BACKUP")
                        self.assertEqual(instance.value("priority"), [inventory["KEEPALIVED_PRIORITY"]])
                        self.assertEqual(instance.value("interface"), [inventory["PRIVATE_INTERFACE"]])
                        self.assertEqual(instance.value("advert_int"), ["1"])
                        self.assertFalse(instance.has("authentication"))

    def test_edge_moves_both_addresses_together_in_one_sync_group(self) -> None:
        inventory = _inventory()
        for node in PAIRS["edge.conf.tmpl"]:
            with self.subTest(node=node):
                config = parse(_render("edge.conf.tmpl", node))
                instances = {block.words[1]: block for block in config.all("vrrp_instance")}
                self.assertEqual(len(instances), 2)
                groups = config.all("vrrp_sync_group")
                self.assertEqual(len(groups), 1, "exactly one sync group")
                members = [words[0] for words in groups[0].items("group")]
                self.assertEqual(sorted(members), sorted(instances), "the group holds both instances")

                moved = {name: block.items("virtual_ipaddress") for name, block in instances.items()}
                self.assertEqual(
                    sorted(moved.values()),
                    sorted([
                        [[f"{inventory['PUBLIC_SIP_IP']}/32", "dev", inventory["PUBLIC_INTERFACE"]]],
                        [[f"{inventory['EDGE_PRIVATE_VIP']}/32", "dev", inventory["PRIVATE_INTERFACE"]]],
                    ]),
                )
                vrids = sorted(block.value("virtual_router_id")[0] for block in instances.values())
                self.assertEqual(vrids, sorted([inventory["EDGE_PUBLIC_VRID"], inventory["EDGE_PRIVATE_VRID"]]))

                public = next(b for b in instances.values() if b.items("virtual_ipaddress")[0][0].startswith(inventory["PUBLIC_SIP_IP"] + "/"))
                self.assertEqual(public.items("track_interface"), [[inventory["PUBLIC_INTERFACE"]]])
                for block in instances.values():
                    self.assertEqual(block.items("track_script"), [["chk_edge"]])
                    self.assertFalse(block.has("notify_master"), "transitions are reported once, by the group")

                state_file = inventory["EDGE_KEEPALIVED_STATE_FILE"]
                for state in ("MASTER", "BACKUP", "FAULT"):
                    self.assertEqual(
                        groups[0].value(f"notify_{state.lower()}"),
                        [f"{INSTALL_DIR}notify_edge.sh {state} {state_file}"],
                    )

    def test_edge_check_runs_with_weight_0_so_a_failure_is_a_fault(self) -> None:
        inventory = _inventory()
        config = parse(_render("edge.conf.tmpl", "edge1"))
        script = config.one("vrrp_script")
        self.assertEqual(script.words[1], "chk_edge")
        self.assertEqual(
            script.value("script"),
            [f"{INSTALL_DIR}check_edge.sh --interface {inventory['PRIVATE_INTERFACE']} --ng 127.0.0.1:2223"],
        )
        self.assertEqual(script.value("weight"), ["0"])
        self.assertTrue(script.has("init_fail"), "a server is not eligible before its first passing check")

    def test_sip_moves_the_active_asterisk_address(self) -> None:
        inventory = _inventory()
        for node in PAIRS["sip.conf.tmpl"]:
            with self.subTest(node=node):
                config = parse(_render("sip.conf.tmpl", node))
                self.assertEqual(config.all("vrrp_sync_group"), [])
                (instance,) = config.all("vrrp_instance")
                self.assertEqual(
                    instance.items("virtual_ipaddress"),
                    [[f"{inventory['ACTIVE_ASTERISK_IP']}/32", "dev", inventory["PRIVATE_INTERFACE"]]],
                )
                self.assertEqual(instance.value("virtual_router_id"), [inventory["SIP_VRID"]])
                state_file = inventory["SIP_KEEPALIVED_STATE_FILE"]
                for state in ("MASTER", "BACKUP", "FAULT", "STOP"):
                    self.assertEqual(
                        instance.value(f"notify_{state.lower()}"),
                        [f"{INSTALL_DIR}notify_sip.sh {state} {state_file}"],
                    )

    def test_sip_stamp_only_lowers_the_priority_and_never_faults(self) -> None:
        inventory = _inventory()
        config = parse(_render("sip.conf.tmpl", "sip1"))
        scripts = {block.words[1]: block for block in config.all("vrrp_script")}
        self.assertEqual(sorted(scripts), ["chk_asterisk", "chk_reconcile_stamp"])

        health = scripts["chk_asterisk"]
        self.assertEqual(
            health.value("script"),
            [f"{INSTALL_DIR}check_asterisk.sh health --transport {inventory['ASTERISK_EDGE_TRANSPORT']}"],
        )
        self.assertEqual(health.value("weight"), ["0"], "Asterisk not answering is a fault")
        self.assertTrue(health.has("init_fail"))

        stamp = scripts["chk_reconcile_stamp"]
        self.assertEqual(
            stamp.value("script"),
            [f"{INSTALL_DIR}check_asterisk.sh stamp --stamp-file {inventory['SIP_RECONCILE_STAMP_FILE']} --max-age 600"],
        )
        weight = int(stamp.value("weight")[0])
        self.assertLess(weight, 0, "an old stamp lowers the priority")
        self.assertGreaterEqual(int(inventory["KEEPALIVED_PRIORITY"]) + weight, 1, "and never reaches 0 (a fault)")

        (instance,) = config.all("vrrp_instance")
        self.assertEqual(sorted(instance.items("track_script")), [["chk_asterisk"], ["chk_reconcile_stamp"]])

    def test_every_script_has_a_timeout_and_is_installed_from_this_folder(self) -> None:
        for template, nodes in PAIRS.items():
            config = parse(_render(template, nodes[0]))
            for script in config.all("vrrp_script"):
                with self.subTest(template=template, script=script.words[1]):
                    interval, timeout = int(script.value("interval")[0]), int(script.value("timeout")[0])
                    self.assertGreaterEqual(interval, 1)
                    self.assertGreaterEqual(timeout, 1)
            commands = [block.value("script")[0] for block in config.all("vrrp_script")]
            for holder in config.all("vrrp_instance") + config.all("vrrp_sync_group"):
                commands += [child.words[1] for child in holder.children if child.words[0].startswith("notify")]
            self.assertTrue(commands)
            for command in commands:
                with self.subTest(template=template, command=command):
                    program = command.split()[0]
                    self.assertTrue(program.startswith(INSTALL_DIR), "keepalived script security needs a full root-owned path")
                    self.assertIn(program[len(INSTALL_DIR):], SCRIPTS)
                    self.assertTrue((KEEPALIVED / program[len(INSTALL_DIR):]).is_file())

    def test_the_two_nodes_of_a_pair_differ_only_in_own_and_peer_addresses(self) -> None:
        inventory = _inventory()
        for template, (first, second) in PAIRS.items():
            with self.subTest(template=template):
                one, two = _render(template, first), _render(template, second)
                lines_one, lines_two = one.splitlines(), two.splitlines()
                self.assertEqual(len(lines_one), len(lines_two))
                differing = [(a, b) for a, b in zip(lines_one, lines_two) if a != b]
                self.assertTrue(any("unicast_src_ip" in a for a, _ in differing), "the source address must differ")
                own_one = _addresses(render.node_values(inventory, first))
                own_two = _addresses(render.node_values(inventory, second))
                for a, b in differing:
                    self.assertEqual(_normalise(a, own_one), _normalise(b, own_two), (a, b))

    def test_a_priority_override_changes_only_the_priority_lines(self) -> None:
        for template, nodes in PAIRS.items():
            with self.subTest(template=template):
                plain = _render(template, nodes[0]).splitlines()
                preferred = _render(template, nodes[0], KEEPALIVED_PRIORITY="110").splitlines()
                differing = [b for a, b in zip(plain, preferred) if a != b]
                self.assertTrue(differing)
                self.assertTrue(all(line.strip() == "priority 110" for line in differing), differing)

    def test_no_render_holds_a_placeholder_change_me_or_a_shared_value(self) -> None:
        for template, nodes in PAIRS.items():
            for node in nodes:
                with self.subTest(template=template, node=node):
                    text = _render(template, node)
                    self.assertNotIn("$", text)
                    self.assertNotIn("CHANGE_ME", text)
                    self.assertIsNone(SHARED_VALUE_WORDS.search(text))
                    self.assertTrue(text.endswith("\n"))

    def test_edge_template_is_refused_for_a_server_without_a_public_address(self) -> None:
        with self.assertRaises(render.RenderError) as caught:
            _render("edge.conf.tmpl", "sip1")
        self.assertIn("NODE_PUBLIC_IP", str(caught.exception))

    def test_command_line_render_equals_the_module_render(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "keepalived.conf"
            result = subprocess.run(
                [sys.executable, "-I", str(RENDER_PY), "--inventory", str(EXAMPLE), "--node", "sip2",
                 "--template", str(KEEPALIVED / "sip.conf.tmpl"), "--out", str(out)],
                capture_output=True,
                text=True,
                timeout=60,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(out.read_text(encoding="utf-8"), _render("sip.conf.tmpl", "sip2"))


# --- the shell scripts ---------------------------------------------------------

def _real_bash() -> str | None:
    git_bash = Path("C:/Program Files/Git/bin/bash.exe")
    if git_bash.exists():
        return str(git_bash)
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found
    return None


BASH = _real_bash()


def _posix(path: Path) -> str:
    """A path the bash under test reads as absolute (``C:/x`` becomes ``/c/x``)."""
    text = Path(path).as_posix()
    if len(text) > 2 and text[1] == ":" and text[2] == "/":
        return "/" + text[0].lower() + text[2:]
    return text


ASTERISK_STUB = r"""#!/usr/bin/env bash
# Stub for the Asterisk command line tool: asterisk -rx '<command>'
printf '%s\n' "$*" >> "$STUB_LOG"
case "$2" in
    'core show uptime') mode=${STUB_UPTIME:-ok} ;;
    'pjsip show transports') mode=${STUB_TRANSPORTS:-ok} ;;
    *) exit 99 ;;
esac
header='Transport:  <TransportId........>  <Type>  <cos>  <tos>  <BindAddress....................>'
case "$2:$mode" in
    'core show uptime:ok') printf 'System uptime: 3 hours, 2 minutes, 1 second\nLast reload: 3 hours, 2 minutes\n' ;;
    'pjsip show transports:ok')
        printf '\n%s\n====\n\nTransport:  transport-udp          udp      0      0  10.10.1.20:5060\n' "$header"
        printf 'Transport:  transport-edge-tcp     tcp      0      0  10.10.1.20:5060\n\nObjects found: 2\n' ;;
    'pjsip show transports:udp-only')
        printf '\n%s\n====\n\nTransport:  transport-edge-tcp     udp      0      0  10.10.1.20:5060\n' "$header" ;;
    'pjsip show transports:missing')
        printf '\n%s\n====\n\nTransport:  transport-udp          udp      0      0  10.10.1.20:5060\n' "$header" ;;
    *:empty) ;;
    *:fail) printf 'Unable to connect to remote asterisk (does /var/run/asterisk/asterisk.ctl exist?)\n'; exit 1 ;;
    *:hang) sleep 10 ;;
    *) exit 98 ;;
esac
"""

OPENSIPS_CLI_STUB = r"""#!/usr/bin/env bash
# Stub for the two local OpenSIPS management requests.
printf '%s\n' "$*" >> "$STUB_LOG"
if [[ "$*" == "-x mi rtpengine_show" ]]; then
    case "$STUB_MI" in
        show-fail) exit 1 ;;
        show-hang) sleep 10 ;;
        *) printf '%s\n' "$STUB_RELAYS" ;;
    esac
    exit 0
fi
[[ "$*" == "-x mi uptime" ]] || exit 1
case "${STUB_MI:-ok}" in
    ok|show-*) printf '{\n    "Now": "Wed Dec 16 10:00:00 2026",\n    "Up since": "Wed Dec 16 09:00:00 2026",\n    "Up time": "3600 [sec]"\n}\n' ;;
    fail) printf 'ERROR: cannot reach the management interface\n' >&2; exit 1 ;;
    no-uptime) printf '{"code": -32601, "message": "Method not found"}\n' ;;
    hang) sleep 10 ;;
esac
"""

RECORDING_STUB = r"""#!/usr/bin/env bash
# Records that it ran, with its arguments, and answers nothing.
printf '%s\n' "$*" >> "$STUB_LOG"
"""

FAILING_STUB = """#!/usr/bin/env bash
exit 1
"""

HANGING_STUB = """#!/usr/bin/env bash
sleep 10
"""

# A hung command may add at most its own time limit to a run; this slack covers
# process start-up on a loaded machine. Without the limit, a hang adds ~10 s.
HANG_SLACK = 2.0


class _ShellCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.log = self.tmp / "stub.log"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def stub(self, name: str, text: str) -> Path:
        path = self.tmp / "stubs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        path.chmod(0o755)
        return path

    def run_script(self, script: str, *args: str, env: dict[str, str] | None = None) -> tuple[subprocess.CompletedProcess, float]:
        full_env = {k: v for k, v in os.environ.items() if not k.startswith(("KA_", "STUB_"))}
        full_env["STUB_LOG"] = _posix(self.log)
        full_env.update(env or {})
        started = time.monotonic()
        result = subprocess.run(
            [BASH, _posix(KEEPALIVED / script), *args],
            capture_output=True,
            text=True,
            env=full_env,
            timeout=60,
        )
        return result, time.monotonic() - started

    def stub_calls(self) -> list[str]:
        if not self.log.exists():
            return []
        return self.log.read_text(encoding="utf-8").splitlines()

    def assert_bounded(self, elapsed: float, healthy: float, limit: float, what: str) -> None:
        """The run took at most ``limit`` seconds (plus slack) longer than a healthy run."""
        self.assertLess(
            elapsed - healthy,
            limit + HANG_SLACK,
            f"{what}: {elapsed:.2f} s, against {healthy:.2f} s for a healthy run",
        )


@unittest.skipIf(BASH is None, "no POSIX bash on PATH (the System32 WSL launcher is not used)")
class ShellSyntaxTests(unittest.TestCase):
    def test_every_script_passes_bash_n(self) -> None:
        for name in SCRIPTS:
            with self.subTest(script=name):
                result = subprocess.run([BASH, "-n", _posix(KEEPALIVED / name)], capture_output=True, text=True, timeout=60)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(result.stderr, "")

    def test_scripts_are_static_files_without_placeholders_and_with_lf_endings(self) -> None:
        for name in SCRIPTS:
            with self.subTest(script=name):
                data = (KEEPALIVED / name).read_bytes()
                self.assertTrue(data.startswith(b"#!/usr/bin/env bash\n"))
                self.assertNotIn(b"\r", data)
                self.assertNotIn(b"CHANGE_ME", data)


@unittest.skipIf(BASH is None, "no POSIX bash on PATH (the System32 WSL launcher is not used)")
class CheckAsteriskTests(_ShellCase):
    TRANSPORT = "transport-edge-tcp"

    def health(self, limit: str | None = "5", **stub_modes: str) -> tuple[subprocess.CompletedProcess, float]:
        """Run the health mode. A test about something other than the time limit
        gives the stub 5 s, so a slow start on a loaded machine cannot fail it;
        ``limit=None`` keeps the script's own 2 s."""
        env = {"KA_ASTERISK": _posix(self.stub("asterisk", ASTERISK_STUB))}
        env.update({f"STUB_{name.upper()}": mode for name, mode in stub_modes.items()})
        args = ["health", "--transport", self.TRANSPORT] + (["--timeout", limit] if limit else [])
        return self.run_script("check_asterisk.sh", *args, env=env)

    def test_exits_0_when_asterisk_answers_and_the_transport_is_loaded(self) -> None:
        result, _ = self.health()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_asks_asterisk_only_for_uptime_and_transports(self) -> None:
        self.health()
        self.assertEqual(self.stub_calls(), ["-rx core show uptime", "-rx pjsip show transports"])

    def test_exits_1_when_asterisk_does_not_answer(self) -> None:
        for mode in ("fail", "empty"):
            with self.subTest(mode=mode):
                result, _ = self.health(uptime=mode)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("core show uptime", result.stderr)

    def test_exits_non_zero_within_about_3_seconds_when_asterisk_hangs(self) -> None:
        _, healthy = self.health(limit=None)
        result, elapsed = self.health(limit=None, uptime="hang")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assert_bounded(elapsed, healthy, 2, "the 2 s limit on 'core show uptime' must hold")

    def test_exits_2_when_the_edge_transport_is_not_loaded_as_tcp(self) -> None:
        for mode in ("missing", "udp-only", "fail", "empty"):
            with self.subTest(mode=mode):
                result, _ = self.health(transports=mode)
                self.assertEqual(result.returncode, 2, result.stderr)

    def test_exits_2_in_bounded_time_when_the_transport_list_hangs(self) -> None:
        _, healthy = self.health(limit=None)
        result, elapsed = self.health(limit=None, transports="hang")
        self.assertEqual(result.returncode, 2, result.stderr)
        self.assert_bounded(elapsed, healthy, 2, "the 2 s limit on 'pjsip show transports' must hold")

    def test_an_old_stamp_lowers_priority_only(self) -> None:
        """Health ignores the stamp (still 0); the stamp mode gives the weighted
        script its failure, which the configuration turns into a lower priority."""
        stamp = self.tmp / "run" / "asterisk-reconcile.stamp"
        stamp.parent.mkdir(parents=True)
        stamp.write_text("", encoding="utf-8")
        eleven_minutes_ago = time.time() - 660
        os.utime(stamp, (eleven_minutes_ago, eleven_minutes_ago))

        result, _ = self.health()
        self.assertEqual(result.returncode, 0, result.stderr)
        result, _ = self.run_script("check_asterisk.sh", "stamp", "--stamp-file", _posix(stamp), "--max-age", "600")
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertIn("priority", result.stderr)

    def test_stamp_mode_fresh_missing_and_never_asks_asterisk(self) -> None:
        stamp = self.tmp / "asterisk-reconcile.stamp"
        stamp.write_text("", encoding="utf-8")
        env = {"KA_ASTERISK": _posix(self.stub("asterisk", ASTERISK_STUB))}
        result, _ = self.run_script("check_asterisk.sh", "stamp", "--stamp-file", _posix(stamp), env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        nine_minutes_ago = time.time() - 540
        os.utime(stamp, (nine_minutes_ago, nine_minutes_ago))
        result, _ = self.run_script("check_asterisk.sh", "stamp", "--stamp-file", _posix(stamp), "--max-age", "600", env=env)
        self.assertEqual(result.returncode, 0, result.stderr)
        result, _ = self.run_script("check_asterisk.sh", "stamp", "--stamp-file", _posix(self.tmp / "absent.stamp"), env=env)
        self.assertEqual(result.returncode, 1)
        self.assertEqual(self.stub_calls(), [], "the stamp mode never runs Asterisk")

    def test_usage_errors_exit_64(self) -> None:
        cases = (
            (),
            ("nonsense",),
            ("health",),
            ("health", "--transport"),
            ("health", "--transport", "bad name"),
            ("health", "--transport", "transport-edge-tcp", "--timeout", "0"),
            ("health", "--transport", "transport-edge-tcp", "--timeout", "31"),
            ("health", "--transport", "transport-edge-tcp", "--timeout", "1.5"),
            ("stamp",),
            ("stamp", "--stamp-file", "relative/path"),
            ("stamp", "--stamp-file", "/run/x.stamp", "--max-age", "ten"),
        )
        for args in cases:
            with self.subTest(args=args):
                result, _ = self.run_script("check_asterisk.sh", *args)
                self.assertEqual(result.returncode, 64, result.stderr)


class _NgResponder:
    """A UDP server that answers rtpengine's ng "ping" the way rtpengine does."""

    def __init__(self, mode: str) -> None:
        self.mode = mode
        self.received: list[bytes] = []
        self._stop = threading.Event()
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.settimeout(0.1)
        self.port = self.sock.getsockname()[1]
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                data, peer = self.sock.recvfrom(65535)
            except (socket.timeout, OSError):
                continue
            self.received.append(data)
            cookie = data.split(b" ", 1)[0]
            if self.mode == "pong":
                self.sock.sendto(cookie + b" d6:result4:ponge", peer)
            elif self.mode == "error":
                self.sock.sendto(cookie + b" d6:result5:error12:error-reason7:unknowne", peer)

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)
        self.sock.close()


@unittest.skipIf(BASH is None, "no POSIX bash on PATH (the System32 WSL launcher is not used)")
class CheckEdgeTests(_ShellCase):
    INTERFACE = "eth0.4000"

    def setUp(self) -> None:
        super().setUp()
        self.responder: _NgResponder | None = None
        self.set_interface("up", "1")

    def tearDown(self) -> None:
        if self.responder is not None:
            self.responder.close()
        super().tearDown()

    def set_interface(self, operstate: str | None, carrier: str | None) -> None:
        folder = self.tmp / "net" / self.INTERFACE
        folder.mkdir(parents=True, exist_ok=True)
        for name, value in (("operstate", operstate), ("carrier", carrier)):
            path = folder / name
            if value is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(value + "\n", encoding="utf-8", newline="\n")

    def check(
        self,
        mi: str = "ok",
        ng: str = "pong",
        python: str | None = None,
        mi_limit: str | None = "5",
        ng_limit: str | None = "5",
        relay: str = "enabled",
    ) -> tuple[subprocess.CompletedProcess, float]:
        """Run the edge check. Limits default to 5 s so that a slow stub start on
        a loaded machine cannot fail a test about something else; ``None``
        keeps the script's own 1 s."""
        if self.responder is not None:
            self.responder.close()
            self.responder = None
        if ng == "closed":
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
            probe.close()
        else:
            self.responder = _NgResponder(ng)
            port = self.responder.port
        self.stub("asterisk", RECORDING_STUB)
        node = {"url": f"udp:127.0.0.1:{port}", "index": 0, "disabled": 0, "weight": 1, "recheck_ticks": 0}
        nodes = [node]
        if relay == "disabled":
            node.update(disabled=1, recheck_ticks=60)
        elif relay == "other":
            node.update(url=f"udp:127.0.0.2:{port}")
        elif relay == "missing":
            del node["disabled"]
        elif relay == "boolean":
            node.update(disabled=False)
        elif relay == "zero-weight":
            node.update(weight=0)
        elif relay == "extra":
            nodes.append(dict(node, index=1, disabled=1))
        report = [{"Set": 1 if relay == "wrong-set" else 0, "Nodes": nodes}]
        env = {
            "KA_OPENSIPS_CLI": _posix(self.stub("opensips-cli", OPENSIPS_CLI_STUB)),
            "STUB_RELAYS": "bad reply" if relay == "malformed" else json.dumps(report, indent=4),
            "KA_PYTHON": python or _posix(Path(sys.executable)),
            "KA_SYSFS_NET": _posix(self.tmp / "net"),
            "STUB_MI": mi,
            # An Asterisk tool on PATH that records any call: the edge check must never run it.
            "PATH": str(self.tmp / "stubs") + os.pathsep + os.environ.get("PATH", ""),
        }
        args = ["--interface", self.INTERFACE, "--ng", f"127.0.0.1:{port}"]
        args += ["--mi-timeout", mi_limit] if mi_limit else []
        args += ["--ng-timeout", ng_limit] if ng_limit else []
        return self.run_script("check_edge.sh", *args, env=env)

    def test_exits_0_when_opensips_rtpengine_and_the_interface_are_up(self) -> None:
        result, _ = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(len(self.responder.received), 1)
        self.assertRegex(self.responder.received[0], rb"\A\S+ d7:command4:pinge\Z", "a well-formed ng ping")

    def test_asks_only_for_management_uptime_and_the_local_relay(self) -> None:
        self.check()
        self.assertEqual(self.stub_calls(), ["-x mi uptime", "-x mi rtpengine_show"], "no PBX or registration query")

    def test_a_responsive_relay_must_also_be_usable_by_opensips(self) -> None:
        for relay in ("disabled", "other", "missing", "boolean", "zero-weight", "extra", "wrong-set", "malformed"):
            with self.subTest(relay=relay):
                result, _ = self.check(relay=relay)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("rtpengine", result.stderr)
                self.assertNotIn("127.0.0.2", result.stderr)
                self.assertEqual(self.responder.received, [])

    def test_exits_1_when_the_management_interface_fails(self) -> None:
        for mode in ("fail", "no-uptime", "show-fail"):
            with self.subTest(mode=mode):
                result, _ = self.check(mi=mode)
                self.assertEqual(result.returncode, 1, result.stderr)

    def test_exits_1_within_about_2_seconds_when_the_management_interface_hangs(self) -> None:
        _, healthy = self.check(mi_limit=None)
        for mode in ("hang", "show-hang"):
            with self.subTest(mode=mode):
                result, elapsed = self.check(mi=mode, mi_limit=None)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assert_bounded(elapsed, healthy, 1, "the 1 s management limit applies to each request")

    def test_exits_2_when_rtpengine_does_not_answer_the_ping(self) -> None:
        _, healthy = self.check(ng_limit=None)
        for mode in ("silent", "error", "closed"):
            with self.subTest(mode=mode):
                result, elapsed = self.check(ng=mode, ng_limit=None)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assert_bounded(elapsed, healthy, 2, "the ping is bounded")

    def test_exits_2_when_the_ping_tool_fails_or_hangs(self) -> None:
        _, healthy = self.check(ng_limit=None)
        for name, text in (("failing-python", FAILING_STUB), ("hanging-python", HANGING_STUB)):
            with self.subTest(tool=name):
                result, elapsed = self.check(python=_posix(self.stub(name, text)), ng_limit=None)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assert_bounded(elapsed, healthy, 2, "the ping is bounded")

    def test_exits_3_when_the_private_interface_is_not_up(self) -> None:
        for operstate, carrier in (("down", "0"), ("lowerlayerdown", "0"), ("up", "0"), (None, None), ("unknown", None)):
            with self.subTest(operstate=operstate, carrier=carrier):
                self.set_interface(operstate, carrier)
                result, _ = self.check()
                self.assertEqual(result.returncode, 3, result.stderr)
                self.assertEqual(self.stub_calls(), [], "the cheap interface check runs first")

    def test_an_interface_reporting_unknown_with_carrier_counts_as_up(self) -> None:
        self.set_interface("unknown", "1")
        result, _ = self.check()
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_usage_errors_exit_64(self) -> None:
        for args in ((), ("--interface",), ("--interface", "eth0/../x"), ("--interface", "eth0", "--ng", "127.0.0.1"),
                     ("--interface", "eth0", "--ng", "127.0.0.1:0"), ("--interface", "eth0", "--other"),
                     ("--interface", "eth0", "--mi-timeout", "0"), ("--interface", "eth0", "--ng-timeout", "0"),
                     ("--interface", "eth0", "--mi-timeout", "1.5"), ("--interface", "eth0", "--ng-timeout", "31")):
            with self.subTest(args=args):
                result, _ = self.run_script("check_edge.sh", *args)
                self.assertEqual(result.returncode, 64, result.stderr)


@unittest.skipIf(BASH is None, "no POSIX bash on PATH (the System32 WSL launcher is not used)")
class NotifyTests(_ShellCase):
    def notify(
        self, script: str, *args: str, logger: str | None = None, cli: str = RECORDING_STUB,
    ) -> subprocess.CompletedProcess:
        env = {"KA_LOGGER": logger or _posix(self.stub("logger", RECORDING_STUB))}
        if script == "notify_edge.sh":
            # An installed host may have a real table and a working management
            # client. Redirect both in the test copy before running any hook.
            source = (KEEPALIVED / script).read_text(encoding="utf-8")
            for original, local in (
                ("/etc/opensips/dbtext/registrant", self.tmp / "registrant"),
                ("opensips-cli", self.stub("opensips-cli", cli)),
            ):
                self.assertEqual(source.count(original), 1)
                source = source.replace(original, shlex.quote(_posix(local)))
            script = str(self.stub(script, source))
        result, _ = self.run_script(script, *args, env=env)
        return result

    @staticmethod
    def read_state(path: Path) -> dict[str, str]:
        return dict(line.split("=", 1) for line in path.read_text(encoding="utf-8").splitlines())

    def test_each_state_is_written_with_its_time_and_logged_once(self) -> None:
        for script, pair in (("notify_edge.sh", "edge"), ("notify_sip.sh", "sip")):
            state_file = self.tmp / "run" / "talky" / f"keepalived-{pair}.state"
            for state in ("MASTER", "BACKUP", "FAULT", "STOP"):
                with self.subTest(script=script, state=state):
                    self.log.unlink(missing_ok=True)
                    before = int(time.time())
                    result = self.notify(script, state, _posix(state_file))
                    self.assertEqual(result.returncode, 0, result.stderr)
                    values = self.read_state(state_file)
                    self.assertEqual(sorted(values), ["KEEPALIVED_PAIR", "KEEPALIVED_STATE", "KEEPALIVED_STATE_EPOCH", "KEEPALIVED_STATE_SINCE"])
                    self.assertEqual(values["KEEPALIVED_PAIR"], pair)
                    self.assertEqual(values["KEEPALIVED_STATE"], state)
                    epoch = int(values["KEEPALIVED_STATE_EPOCH"])
                    self.assertTrue(before - 5 <= epoch <= int(time.time()) + 5)
                    self.assertEqual(
                        values["KEEPALIVED_STATE_SINCE"],
                        datetime.fromtimestamp(epoch, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    )
                    calls = self.stub_calls()
                    self.assertEqual(len(calls), 1, calls)
                    self.assertIn(f"pair={pair} state={state}", calls[0])
            leftovers = [p.name for p in state_file.parent.iterdir() if p.name.startswith(".")]
            self.assertEqual(leftovers, [], "no temporary file is left behind")

    def test_a_write_error_is_logged_and_still_exits_0(self) -> None:
        blocker = self.tmp / "not-a-folder"
        blocker.write_text("", encoding="utf-8")
        for script in ("notify_edge.sh", "notify_sip.sh"):
            with self.subTest(script=script):
                self.log.unlink(missing_ok=True)
                result = self.notify(script, "MASTER", _posix(blocker / "keepalived.state"))
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.stub_calls()
                self.assertEqual(len(calls), 1, calls)
                self.assertIn("could not write", calls[0])
                self.assertEqual(blocker.read_text(encoding="utf-8"), "")

    def test_an_unknown_state_or_a_relative_path_changes_nothing_and_exits_0(self) -> None:
        state_file = self.tmp / "keepalived.state"
        for script in ("notify_edge.sh", "notify_sip.sh"):
            for args in (("PROMOTED", _posix(state_file)), (), ("MASTER", "relative.state")):
                with self.subTest(script=script, args=args):
                    self.log.unlink(missing_ok=True)
                    result = self.notify(script, *args)
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse(state_file.exists())
                    self.assertEqual(len(self.stub_calls()), 1)

    def test_a_missing_logger_still_writes_the_state_and_exits_0(self) -> None:
        state_file = self.tmp / "keepalived.state"
        result = self.notify("notify_sip.sh", "BACKUP", _posix(state_file), logger=_posix(self.tmp / "no-such-logger"))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_state(state_file)["KEEPALIVED_STATE"], "BACKUP")
        self.assertEqual(len(result.stderr.strip().splitlines()), 1, result.stderr)

    def test_only_master_activates_registration_with_a_table(self) -> None:
        state_file = self.tmp / "edge.state"
        (self.tmp / "registrant").touch()
        for state in ("BACKUP", "FAULT", "STOP", "MASTER"):
            with self.subTest(state=state):
                self.log.unlink(missing_ok=True)
                result = self.notify("notify_edge.sh", state, _posix(state_file))
                self.assertEqual(result.returncode, 0, result.stderr)
                calls = self.stub_calls()
                self.assertIn(f"state={state}", calls[0])
                expected = ["-x mi clusterer_shtag_set_active lines/1"] if state == "MASTER" else []
                self.assertEqual(calls[1:], expected)

    def test_registration_failure_is_logged_separately_from_the_address_state(self) -> None:
        state_file = self.tmp / "edge.state"
        (self.tmp / "registrant").touch()
        result = self.notify("notify_edge.sh", "MASTER", _posix(state_file), cli=FAILING_STUB)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.read_state(state_file)["KEEPALIVED_STATE"], "MASTER")
        self.assertIn("could not activate line registration", self.stub_calls()[-1])

    def test_edge_hook_has_the_marked_place_for_line_registration_on_the_master_only(self) -> None:
        lines = (KEEPALIVED / "notify_edge.sh").read_text(encoding="utf-8").splitlines()
        begin = [n for n, line in enumerate(lines) if "BEGIN line registration" in line]
        end = [n for n, line in enumerate(lines) if "END line registration" in line]
        self.assertEqual((len(begin), len(end)), (1, 1))
        guard = [n for n, line in enumerate(lines) if re.match(r'\s*if \[ "\$STATE" = MASTER \]; then', line)]
        self.assertEqual(len(guard), 1)
        self.assertLess(guard[0], begin[0])
        self.assertLess(begin[0], end[0])
        self.assertNotIn("registration", (KEEPALIVED / "notify_sip.sh").read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
