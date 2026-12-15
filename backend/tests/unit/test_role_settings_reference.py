"""Tests for the role settings reference .

``backend/deploy/roles/load-role.sh`` is sourced by real bash (under
``set -eu``) with a temporary role file, with none, and with bad ones.
``role.env.example`` must be all comments and its defaults must equal the
loader's. Light style: standard library only, never imports ``app``. Runs
directly (``python -I``) and under pytest. Skips when no POSIX bash is found.
``HA_LOAD_ROLE_SH`` may point the tests at another copy of the loader.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
ROLES = BACKEND / "deploy" / "roles"
LOAD_ROLE = Path(os.environ.get("HA_LOAD_ROLE_SH", ROLES / "load-role.sh"))
EXAMPLE = ROLES / "role.env.example"

SETTINGS = (
    "TALKY_SERVER_NAME",
    "TALKY_SERVER_ROLES",
    "TALKY_SINGLETON",
    "TALKY_PRIVATE_IP",
    "TALKY_APP_PEERS",
    "TALKY_LB_SOURCE_CIDR",
    "TALKY_DEPS_MODE",
    "TALKY_HA_VIPS",
    "TALKY_PATRONI_URLS",
    "TALKY_ROLE_TOPOLOGY",
)
SHOWN = ("TALKY_ROLE_FILE",) + SETTINGS + ("TALKY_EXTRA_SETTING",)

# Sources the loader the way other scripts will, then prints what it set and
# whether a child process sees it (exported).
HARNESS = (
    "set -eu\n"
    '. "$1"\n'
    + "".join(f"printf '%s=%s\\n' {name} \"${{{name}-<unset>}}\"\n" for name in SHOWN)
    + "printf 'CHILD_ROLES=%s\\n' \"$(sh -c 'printf %s \"${TALKY_SERVER_ROLES-<unset>}\"')\"\n"
)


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
class LoadRoleTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _source(self, role_file: Path | None, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
        env = {k: v for k, v in os.environ.items() if not k.startswith("TALKY_")}
        if role_file is not None:
            env["TALKY_ROLE_FILE"] = role_file.as_posix()
        env.update(extra_env or {})
        return subprocess.run(
            [BASH, "-c", HARNESS, "load-role-test", LOAD_ROLE.as_posix()],
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )

    def _values(self, role_file: Path | None, extra_env: dict[str, str] | None = None) -> dict[str, str]:
        result = self._source(role_file, extra_env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stderr, "", "the loader prints nothing on success")
        return dict(line.split("=", 1) for line in result.stdout.splitlines())

    def _role_file(self, text: str, name: str = "role.env") -> Path:
        path = self.tmp / name
        path.write_bytes(text.encode("utf-8"))
        return path

    def _assert_defaults(self, values: dict[str, str], role_file: Path) -> None:
        self.assertEqual(values["TALKY_SERVER_ROLES"], "all")
        self.assertEqual(values["TALKY_DEPS_MODE"], "docker")
        self.assertEqual(values["TALKY_SINGLETON"], "yes")
        self.assertNotEqual(values["TALKY_SERVER_NAME"], "", "defaults to the host name")
        for name in ("TALKY_PRIVATE_IP", "TALKY_APP_PEERS", "TALKY_LB_SOURCE_CIDR", "TALKY_HA_VIPS",
                     "TALKY_PATRONI_URLS", "TALKY_ROLE_TOPOLOGY"):
            self.assertEqual(values[name], "", name)
        self.assertEqual(values["TALKY_ROLE_FILE"], role_file.as_posix())
        self.assertEqual(values["CHILD_ROLES"], "all", "settings are exported")

    def test_absent_file_gives_todays_single_server_defaults(self) -> None:
        missing = self.tmp / "no-such-role.env"
        self._assert_defaults(self._values(missing), missing)

    def test_values_already_in_the_environment_are_replaced_by_the_defaults(self) -> None:
        missing = self.tmp / "no-such-role.env"
        values = self._values(missing, {"TALKY_SERVER_ROLES": "sip", "TALKY_DEPS_MODE": "network", "TALKY_SINGLETON": "no"})
        self._assert_defaults(values, missing)

    def test_default_path_is_etc_talky_role_env(self) -> None:
        probe = subprocess.run([BASH, "-c", "[ -e /etc/talky/role.env ]"], timeout=60)
        if probe.returncode == 0:
            self.skipTest("this machine has a real /etc/talky/role.env")
        values = self._values(None)
        self.assertEqual(values["TALKY_ROLE_FILE"], "/etc/talky/role.env")
        self.assertEqual(values["TALKY_SERVER_ROLES"], "all")

    def test_a_valid_role_file_is_read(self) -> None:
        role_file = self._role_file(
            "# APP-1 of the layout\r\n"
            "\r\n"
            "   # indented comment\r\n"
            "TALKY_SERVER_NAME=app1\r\n"
            "TALKY_SERVER_ROLES=app\r\n"
            "TALKY_SINGLETON=no\r\n"
            'TALKY_DEPS_MODE="network"\r\n'
            "TALKY_PRIVATE_IP=10.10.1.31\r\n"
            "TALKY_APP_PEERS='10.10.1.32'\r\n"
            "TALKY_LB_SOURCE_CIDR=10.10.0.0/24\r\n"
            "TALKY_PATRONI_URLS=\r\n"
            "TALKY_EXTRA_SETTING=kept\r\n"
            "TALKY_HA_VIPS=10.10.1.10 10.10.1.20"
        )
        values = self._values(role_file)
        self.assertEqual(values["TALKY_SERVER_NAME"], "app1")
        self.assertEqual(values["TALKY_SERVER_ROLES"], "app")
        self.assertEqual(values["TALKY_SINGLETON"], "no")
        self.assertEqual(values["TALKY_DEPS_MODE"], "network")
        self.assertEqual(values["TALKY_PRIVATE_IP"], "10.10.1.31")
        self.assertEqual(values["TALKY_APP_PEERS"], "10.10.1.32")
        self.assertEqual(values["TALKY_LB_SOURCE_CIDR"], "10.10.0.0/24")
        self.assertEqual(values["TALKY_PATRONI_URLS"], "")
        self.assertEqual(values["TALKY_EXTRA_SETTING"], "kept")
        self.assertEqual(values["TALKY_HA_VIPS"], "10.10.1.10 10.10.1.20", "last line without a newline is read")
        self.assertEqual(values["CHILD_ROLES"], "app")

    def test_every_single_role_and_a_role_list_are_accepted(self) -> None:
        for given, expected in (("app", "app"), ("sip", "sip"), ("db", "db"), ("edge", "edge"),
                                ("all", "all"), ("app, sip", "app sip"), ("db edge", "db edge")):
            with self.subTest(roles=given):
                values = self._values(self._role_file(f"TALKY_SERVER_ROLES={given}\n"))
                self.assertEqual(values["TALKY_SERVER_ROLES"], expected)

    def test_bad_settings_are_refused_with_one_line_that_never_shows_the_value(self) -> None:
        cases = {
            "role outside the five": ("TALKY_SERVER_ROLES=zzbadrolezz\n", "zzbadrolezz", "TALKY_SERVER_ROLES"),
            "role with a glob": ("TALKY_SERVER_ROLES=*\n", None, "TALKY_SERVER_ROLES"),
            "all with another role": ("TALKY_SERVER_ROLES=all app\n", None, "TALKY_SERVER_ROLES"),
            "only commas": ("TALKY_SERVER_ROLES=,\n", None, "TALKY_SERVER_ROLES"),
            "old deps word": ("TALKY_DEPS_MODE=remote\n", "remote", "TALKY_DEPS_MODE"),
            "singleton word": ("TALKY_SINGLETON=zzmaybezz\n", "zzmaybezz", "TALKY_SINGLETON"),
            "not a TALKY_ line": ("PATH=/zz-evil-path-zz\n", "zz-evil-path-zz", "line 1"),
            "lower case name": ("talky_server_roles=app\n", None, "line 1"),
            "no equals sign": ("# fine\nzz-no-equals-zz\n", "zz-no-equals-zz", "line 2"),
            "role file path inside": ("TALKY_ROLE_FILE=/zz-other-zz\n", "zz-other-zz", "line 1"),
        }
        for label, (text, hidden, named) in cases.items():
            with self.subTest(case=label):
                result = self._source(self._role_file(text))
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertEqual(result.stdout, "", "a refused load must stop the sourcing script")
                lines = result.stderr.strip().splitlines()
                self.assertEqual(len(lines), 1, result.stderr)
                self.assertTrue(lines[0].startswith("load-role: refused:"), lines[0])
                self.assertIn(named, lines[0])
                if hidden is not None:
                    self.assertNotIn(hidden, result.stderr)

    def test_a_role_path_that_is_a_folder_is_refused(self) -> None:
        folder = self.tmp / "role.env"
        folder.mkdir()
        result = self._source(folder)
        self.assertEqual(result.returncode, 1)
        self.assertIn("not a regular file", result.stderr)

    def test_example_is_all_comments_and_its_defaults_equal_the_loader(self) -> None:
        lines = EXAMPLE.read_text(encoding="utf-8").splitlines()
        uncommented = [line for line in lines if line.strip() and not line.startswith("#")]
        self.assertEqual(uncommented, [], "every line of role.env.example is a comment")

        settings = [line[2:] for line in lines if line.startswith("# TALKY_") and "=" in line]
        self.assertEqual([s.split("=", 1)[0] for s in settings], list(SETTINGS), "the example documents every setting, in order")

        defaults = self._values(self.tmp / "absent.env")
        as_is = self._values(self._role_file(EXAMPLE.read_text(encoding="utf-8"), "as-is.env"))
        uncommented_file = self._role_file("\n".join(settings) + "\n", "uncommented.env")
        from_example = self._values(uncommented_file)
        for name in SETTINGS:
            with self.subTest(setting=name):
                self.assertEqual(as_is[name], defaults[name])
                self.assertEqual(from_example[name], defaults[name])
        self.assertEqual(defaults["TALKY_DEPS_MODE"], "docker")


if __name__ == "__main__":
    unittest.main()
