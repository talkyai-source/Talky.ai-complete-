"""Tests for the shared HA template renderer ``infra/ha/render.py`` .

Light style: standard library only, never imports ``app``. Runs directly
(``python -I backend/tests/unit/test_infra_ha_render.py``) and under pytest.
``HA_RENDER_PY`` may point the tests at another copy of the renderer.
"""
from __future__ import annotations

import ast
import builtins
import importlib.util
import io
import ipaddress
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
RENDER_PY = Path(os.environ.get("HA_RENDER_PY", ROOT / "infra" / "ha" / "render.py"))
EXAMPLE = ROOT / "infra" / "ha" / "inventory.example"

CORE_NAMES = (
    "EDGE1_PUBLIC_IP",
    "EDGE2_PUBLIC_IP",
    "PUBLIC_SIP_IP",
    "EDGE1_PRIVATE_IP",
    "EDGE2_PRIVATE_IP",
    "EDGE_PRIVATE_VIP",
    "SIP1_PRIVATE_IP",
    "SIP2_PRIVATE_IP",
    "ACTIVE_ASTERISK_IP",
    "APP1_PRIVATE_IP",
    "APP2_PRIVATE_IP",
    "DB1_PRIVATE_IP",
    "DB2_PRIVATE_IP",
    "PRIVATE_CIDR",
    "LB_SOURCE_CIDR",
    "ADMIN_SOURCE_CIDR",
    "PUBLIC_INTERFACE",
    "PRIVATE_INTERFACE",
    "API_DOMAIN",
)
NODE_NAMES = ("edge1", "edge2", "sip1", "sip2", "app1", "app2", "db1", "db2")


def _load_render():
    spec = importlib.util.spec_from_file_location("ha_render_under_test", RENDER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load_render()


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")
    return path


def _node_inventory() -> dict[str, str]:
    """Distinct addresses per server so a swapped node or peer shows up."""
    return {
        "EDGE1_PRIVATE_IP": "10.10.9.1",
        "EDGE2_PRIVATE_IP": "10.10.9.2",
        "EDGE1_PUBLIC_IP": "192.0.2.201",
        "EDGE2_PUBLIC_IP": "192.0.2.202",
        "SIP1_PRIVATE_IP": "10.10.9.3",
        "SIP2_PRIVATE_IP": "10.10.9.4",
        "APP1_PRIVATE_IP": "10.10.9.5",
        "APP2_PRIVATE_IP": "10.10.9.6",
        "DB1_PRIVATE_IP": "10.10.9.7",
        "DB2_PRIVATE_IP": "10.10.9.8",
    }


class _TempDirCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()


class InventoryTests(_TempDirCase):
    def test_fragments_are_read_in_name_order_and_a_later_one_overrides(self) -> None:
        folder = self.tmp / "inv"
        # Created out of name order on purpose: the order must come from the names.
        _write(folder / "10-middle.env", "SHARED=middle\nONLY_MIDDLE=m\n")
        _write(folder / "20-last.env", "SHARED=last\nONLY_LAST=l\n")
        _write(folder / "00-first.env", "SHARED=first\nONLY_FIRST=f\n")
        _write(folder / "99-notes.txt", "SHARED=not-a-fragment\n")
        values = render.load_inventory(folder)
        self.assertEqual(values["SHARED"], "last")
        self.assertEqual((values["ONLY_FIRST"], values["ONLY_MIDDLE"], values["ONLY_LAST"]), ("f", "m", "l"))

    def test_one_file_is_also_an_inventory(self) -> None:
        file = _write(self.tmp / "one.env", "A=1\n")
        self.assertEqual(render.load_inventory(file), {"A": "1"})

    def test_comments_blank_lines_quotes_crlf_and_bom_are_handled(self) -> None:
        file = self.tmp / "frag.env"
        file.write_bytes(
            "﻿# comment\r\n\r\n  # indented comment\r\nA=plain\r\nB = \"two words\"\r\nC='x'\r\nD=\r\n".encode()
        )
        self.assertEqual(render.load_inventory(file), {"A": "plain", "B": "two words", "C": "x", "D": ""})

    def test_a_line_without_name_and_equals_is_refused_without_echoing_it(self) -> None:
        file = _write(self.tmp / "bad.env", "A=1\nthis line holds zz-sentinel-zz and no equals\n")
        with self.assertRaises(render.RenderError) as caught:
            render.load_inventory(file)
        message = str(caught.exception)
        self.assertIn("bad.env:2", message)
        self.assertNotIn("zz-sentinel-zz", message)

    def test_missing_path_and_empty_folder_are_refused(self) -> None:
        with self.assertRaises(render.RenderError):
            render.load_inventory(self.tmp / "does-not-exist")
        (self.tmp / "empty").mkdir()
        with self.assertRaises(render.RenderError):
            render.load_inventory(self.tmp / "empty")


class RenderTextTests(unittest.TestCase):
    def _refusal(self, text: str, values: dict[str, str]) -> str:
        with self.assertRaises(render.RenderError) as caught:
            render_text_named(text, values)
        message = str(caught.exception)
        self.assertNotIn("\n", message, "error must be one line")
        return message

    def test_values_are_filled(self) -> None:
        self.assertEqual(render.render_text("a=${A} b=${B}\n", {"A": "1", "B": "2"}), "a=1 b=2\n")

    def test_missing_value_is_refused_and_named_with_template_and_line(self) -> None:
        message = self._refusal("ok ${PRESENT}\nmissing ${ABSENT_NAME}\n", {"PRESENT": "x"})
        self.assertIn("demo.tmpl:2", message)
        self.assertIn("${ABSENT_NAME}", message)
        self.assertIn("no value", message)

    def test_change_me_is_refused(self) -> None:
        message = self._refusal("x=${WIDGET}\n", {"WIDGET": "CHANGE_ME"})
        self.assertIn("${WIDGET}", message)
        self.assertIn("CHANGE_ME", message)

    def test_empty_value_is_refused(self) -> None:
        self.assertIn("empty", self._refusal("x=${WIDGET}\n", {"WIDGET": ""}))

    def test_change_me_in_an_unused_name_does_not_matter(self) -> None:
        self.assertEqual(render.render_text("${A}", {"A": "1", "UNUSED": "CHANGE_ME"}), "1")

    def test_bad_ip_is_refused_and_the_value_is_not_echoed(self) -> None:
        for bad in ("zz-not-an-ip-zz", "10.10.1.300", "10.10.1.0/24", " 10.10.1.1"):
            message = self._refusal("x=${NODE_PRIVATE_IP}\n", {"NODE_PRIVATE_IP": bad})
            self.assertIn("${NODE_PRIVATE_IP}", message)
            self.assertIn("not an IP address", message)
            self.assertNotIn(bad.strip(), message)
        for good in ("10.10.1.1", "192.0.2.10", "2001:db8::1"):
            self.assertEqual(render.render_text("${X_IP}", {"X_IP": good}), good)

    def test_a_moving_address_name_is_checked_like_an_address(self) -> None:
        message = self._refusal("x=${EDGE_PRIVATE_VIP}\n", {"EDGE_PRIVATE_VIP": "zz-not-an-ip-zz"})
        self.assertIn("${EDGE_PRIVATE_VIP}", message)
        self.assertIn("not an IP address", message)
        self.assertEqual(render.render_text("${EDGE_PRIVATE_VIP}", {"EDGE_PRIVATE_VIP": "10.10.1.10"}), "10.10.1.10")

    def test_bad_cidr_is_refused(self) -> None:
        for bad in ("10.10.1.5/24", "10.10.1.0/33", "zz-not-a-net-zz"):
            message = self._refusal("x=${PRIVATE_CIDR}\n", {"PRIVATE_CIDR": bad})
            self.assertIn("${PRIVATE_CIDR}", message)
            self.assertIn("not a network", message)
        for good in ("10.10.1.0/24", "192.0.2.240/28", "192.0.2.7/32"):
            self.assertEqual(render.render_text("${X_CIDR}", {"X_CIDR": good}), good)

    def test_bad_port_is_refused(self) -> None:
        for bad in ("0", "65536", "-1", "80a", "5060 ", "٥"):
            message = self._refusal("x=${SIP_PORT}\n", {"SIP_PORT": bad})
            self.assertIn("${SIP_PORT}", message)
            self.assertIn("1 to 65535", message)
        for good in ("1", "5060", "65535"):
            self.assertEqual(render.render_text("${X_PORT}", {"X_PORT": good}), good)

    def test_double_dollar_is_a_literal_dollar(self) -> None:
        text = "cost $$5, nginx $$host, shell $${HOME}, value ${A}\n"
        self.assertEqual(render.render_text(text, {"A": "a"}), "cost $5, nginx $host, shell ${HOME}, value a\n")

    def test_bare_and_stray_dollars_are_refused(self) -> None:
        message = self._refusal("line one\nproxy_set_header Host $host;\n", {"host": "x"})
        self.assertIn("demo.tmpl:2", message)
        self.assertIn("$$host", message)
        self.assertIn("$$", self._refusal("price $ 5\n", {}))
        self._refusal("regex ^a$\n", {})


def render_text_named(text: str, values: dict[str, str]) -> str:
    return render.render_text(text, values, template_name="demo.tmpl")


class NodeTests(unittest.TestCase):
    EXPECTED = {
        # node: (own private, peer, peer private, own public, peer public)
        "edge1": ("10.10.9.1", "edge2", "10.10.9.2", "192.0.2.201", "192.0.2.202"),
        "edge2": ("10.10.9.2", "edge1", "10.10.9.1", "192.0.2.202", "192.0.2.201"),
        "sip1": ("10.10.9.3", "sip2", "10.10.9.4", None, None),
        "sip2": ("10.10.9.4", "sip1", "10.10.9.3", None, None),
        "app1": ("10.10.9.5", "app2", "10.10.9.6", None, None),
        "app2": ("10.10.9.6", "app1", "10.10.9.5", None, None),
        "db1": ("10.10.9.7", "db2", "10.10.9.8", None, None),
        "db2": ("10.10.9.8", "db1", "10.10.9.7", None, None),
    }

    def test_each_of_the_eight_nodes_gets_its_own_and_its_peer_values(self) -> None:
        self.assertEqual(set(self.EXPECTED), set(NODE_NAMES))
        inventory = _node_inventory()
        for node, (own, peer, peer_ip, own_public, peer_public) in self.EXPECTED.items():
            with self.subTest(node=node):
                values = render.node_values(inventory, node)
                self.assertEqual(values["NODE_NAME"], node)
                self.assertEqual(values["NODE_PRIVATE_IP"], own)
                self.assertEqual(values["PEER_NAME"], peer)
                self.assertEqual(values["PEER_PRIVATE_IP"], peer_ip)
                self.assertEqual(values.get("NODE_PUBLIC_IP"), own_public)
                self.assertEqual(values.get("PEER_PUBLIC_IP"), peer_public)
                self.assertEqual(values["DB2_PRIVATE_IP"], "10.10.9.8", "inventory names stay")
        self.assertNotIn("NODE_NAME", inventory, "node_values must not change its input")

    def test_an_unknown_node_is_refused(self) -> None:
        for bad in ("app3", "EDGE1", "", "lb1"):
            with self.subTest(node=bad), self.assertRaises(render.RenderError) as caught:
                render.node_values(_node_inventory(), bad)
            self.assertIn("unknown node", str(caught.exception))

    def test_a_node_whose_address_is_missing_is_refused(self) -> None:
        inventory = _node_inventory()
        del inventory["SIP2_PRIVATE_IP"]
        with self.assertRaises(render.RenderError) as caught:
            render.node_values(inventory, "sip1")
        self.assertIn("SIP2_PRIVATE_IP", str(caught.exception))


class CommandLineTests(_TempDirCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess:
        return subprocess.run(
            [sys.executable, "-I", str(RENDER_PY), *args],
            capture_output=True,
            text=True,
            timeout=60,
        )

    def _main(self, *args: str) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = render.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_command_renders_one_node_and_exits_0(self) -> None:
        template = _write(self.tmp / "peer.conf.tmpl", "me ${NODE_NAME} ${NODE_PRIVATE_IP}\npeer ${PEER_NAME} ${PEER_PRIVATE_IP}\n")
        out = self.tmp / "peer.conf"
        result = self._run("--inventory", str(EXAMPLE), "--node", "sip2", "--template", str(template), "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(out.read_bytes(), b"me sip2 10.10.1.22\npeer sip1 10.10.1.21\n")

    def test_command_exits_1_on_a_refusal_with_one_line_and_writes_nothing(self) -> None:
        template = _write(self.tmp / "broken.tmpl", "fine\nx ${NOT_IN_INVENTORY}\n")
        out = self.tmp / "broken.out"
        result = self._run("--inventory", str(EXAMPLE), "--template", str(template), "--out", str(out))
        self.assertEqual(result.returncode, 1)
        lines = result.stderr.strip().splitlines()
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn("broken.tmpl:2", lines[0])
        self.assertIn("${NOT_IN_INVENTORY}", lines[0])
        self.assertFalse(out.exists())

    def test_command_exits_1_on_an_unknown_node(self) -> None:
        template = _write(self.tmp / "t.tmpl", "${NODE_NAME}\n")
        result = self._run("--inventory", str(EXAMPLE), "--node", "app3", "--template", str(template), "--check")
        self.assertEqual(result.returncode, 1)
        self.assertIn("unknown node", result.stderr)

    def test_set_overrides_the_inventory_and_the_node(self) -> None:
        template = _write(self.tmp / "t.tmpl", "${EDGE1_PUBLIC_IP} ${NODE_NAME} ${EXTRA}\n")
        out = self.tmp / "t.out"
        code, _, err = self._main(
            "--inventory", str(EXAMPLE), "--node", "edge1",
            "--set", "EDGE1_PUBLIC_IP=192.0.2.99", "--set", "NODE_NAME=renamed", "--set", "EXTRA=a=b",
            "--template", str(template), "--out", str(out),
        )
        self.assertEqual(code, 0, err)
        self.assertEqual(out.read_text(encoding="utf-8"), "192.0.2.99 renamed a=b\n")

    def test_a_malformed_set_is_refused(self) -> None:
        template = _write(self.tmp / "t.tmpl", "x\n")
        code, _, err = self._main("--inventory", str(EXAMPLE), "--set", "no-equals-sign", "--template", str(template), "--check")
        self.assertEqual(code, 1)
        self.assertIn("NAME=VALUE", err)

    def test_set_values_are_validated_too(self) -> None:
        template = _write(self.tmp / "t.tmpl", "${EDGE1_PUBLIC_IP}\n")
        code, _, err = self._main("--inventory", str(EXAMPLE), "--set", "EDGE1_PUBLIC_IP=999.1.1.1", "--template", str(template), "--check")
        self.assertEqual(code, 1)
        self.assertIn("not an IP address", err)

    def test_check_writes_nothing(self) -> None:
        template = _write(self.tmp / "t.tmpl", "${API_DOMAIN}\n")
        out = self.tmp / "must-not-exist.out"
        before = sorted(p.name for p in self.tmp.iterdir())
        result = self._run("--inventory", str(EXAMPLE), "--template", str(template), "--check", "--out", str(out))
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(out.exists())
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), before)
        bad = _write(self.tmp / "bad.tmpl", "${NOPE}\n")
        self.assertEqual(self._run("--inventory", str(EXAMPLE), "--template", str(bad), "--check").returncode, 1)

    def test_file_names_are_passed_through_and_their_targets_never_opened(self) -> None:
        sentinel = "zz-file-content-must-not-appear-zz"
        real_target = _write(self.tmp / "real-target.pem", sentinel + "\n")
        missing_target = "/etc/talky/does-not-exist/peer.pem"
        template = _write(self.tmp / "t.tmpl", "include ${REAL_FILE}\ninclude ${MISSING_FILE}\n")
        out = self.tmp / "t.out"
        opened: list[str] = []
        real_open = builtins.open

        def recording_open(file, *args, **kwargs):
            opened.append(os.fspath(file) if not isinstance(file, int) else str(file))
            return real_open(file, *args, **kwargs)

        with mock.patch("builtins.open", recording_open):
            code, _, err = self._main(
                "--inventory", str(EXAMPLE),
                "--set", f"REAL_FILE={real_target}", "--set", f"MISSING_FILE={missing_target}",
                "--template", str(template), "--out", str(out),
            )
        self.assertEqual(code, 0, err)
        rendered = out.read_text(encoding="utf-8")
        self.assertEqual(rendered, f"include {real_target}\ninclude {missing_target}\n")
        self.assertNotIn(sentinel, rendered)
        self.assertTrue(opened, "the recorder must have seen the inventory and template reads")
        self.assertNotIn(str(real_target), opened)
        self.assertNotIn(missing_target, opened)

    def test_output_uses_lf_line_endings(self) -> None:
        template = self.tmp / "crlf.tmpl"
        template.write_bytes(b"a ${API_DOMAIN}\r\nb\r\n")
        out = self.tmp / "crlf.out"
        code, _, err = self._main("--inventory", str(EXAMPLE), "--template", str(template), "--out", str(out))
        self.assertEqual(code, 0, err)
        self.assertEqual(out.read_bytes(), b"a api.example.com\nb\n")


class ExampleInventoryTests(unittest.TestCase):
    def test_example_inventory_loads_and_every_value_validates(self) -> None:
        values = render.load_inventory(EXAMPLE)
        missing = [name for name in CORE_NAMES if name not in values]
        self.assertEqual(missing, [])
        every = "".join(f"{name}=${{{name}}}\n" for name in sorted(values))
        render.render_text(every, values, template_name="every-name")

    def test_example_inventory_renders_for_every_node(self) -> None:
        values = render.load_inventory(EXAMPLE)
        for node in NODE_NAMES:
            with self.subTest(node=node):
                merged = render.node_values(values, node)
                names = ["NODE_NAME", "NODE_PRIVATE_IP", "PEER_NAME", "PEER_PRIVATE_IP"]
                if node.startswith("edge"):
                    names += ["NODE_PUBLIC_IP", "PEER_PUBLIC_IP"]
                render.render_text("".join(f"${{{n}}}\n" for n in names), merged, template_name=node)

    def test_example_addresses_stay_in_the_documentation_and_private_ranges(self) -> None:
        public = ipaddress.ip_network("192.0.2.0/24")
        private = ipaddress.ip_network("10.10.0.0/16")
        values = render.load_inventory(EXAMPLE)
        for name, value in values.items():
            if name.endswith(("_IP", "_VIP")):
                address = ipaddress.ip_address(value)
                self.assertTrue(address in public or address in private, name)
            if name.endswith("_CIDR"):
                net = ipaddress.ip_network(value)
                self.assertTrue(net.subnet_of(public) or net.subnet_of(private), name)


class StandardLibraryOnlyTests(unittest.TestCase):
    def test_render_imports_only_the_standard_library(self) -> None:
        tree = ast.parse(RENDER_PY.read_text(encoding="utf-8"))
        roots = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                roots.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                roots.add(node.module.split(".")[0])
        self.assertEqual(sorted(roots - set(sys.stdlib_module_names) - {"__future__"}), [])


if __name__ == "__main__":
    unittest.main()
