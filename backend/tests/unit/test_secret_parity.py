"""Tests for comparing settings between application servers.

Standard library only; every value below is made up. Runs directly
(`python -I backend/tests/unit/test_secret_parity.py`) and under pytest.
"""
from __future__ import annotations

import hashlib
import hmac
import importlib.util
import io
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "ha" / "secret_parity.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("secret_parity_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


sp = _load_module()

SALT = "c0ffee5a1t" * 4
OTHER_SALT = "d1ff3r3nt5a1t" * 3

# The six settings that are always required to match. One name per line.
SIX_SHARED = (
    "JWT_SECRET",
    "SECRETS_MASTER_KEY",
    "CONNECTOR_ENCRYPTION_KEY",
    "TOTP_ENCRYPTION_KEY",
    "INTERNAL_SERVICE_TOKEN",
    "VOICE_GATEWAY_AUTH_TOKEN",
)

# The wider list the tool was specified with. One name per line.
WIDER_NAMES = (
    "JWT_SECRET",
    "JWT_SECRET_PREVIOUS",
    "SECRET_KEY",
    "SECRETS_MASTER_KEY",
    "KMS_PROVIDER",
    "KMS_KEY_ID",
    "CONNECTOR_ENCRYPTION_KEY",
    "CONNECTOR_ENCRYPTION_KEYS_OLD",
    "TOTP_ENCRYPTION_KEY",
    "AUDIT_LOG_SIGNING_KEY",
    "APP_AUDIT_LOG_SIGNING_KEY",
    "INTERNAL_SERVICE_TOKEN",
    "TELEPHONY_METRICS_TOKEN",
    "ALERTMANAGER_INGEST_TOKEN",
    "STRIPE_SECRET_KEY",
    "STRIPE_WEBHOOK_SECRET",
    "PAYPAL_CLIENT_SECRET",
    "TWILIO_AUTH_TOKEN",
    "VONAGE_SIGNATURE_SECRET",
    "TURNSTILE_SECRET_KEY",
    "S3_ACCESS_KEY_ID",
    "S3_SECRET_ACCESS_KEY",
    "ASTERISK_ARI_PASSWORD",
    "PASSKEY_RP_ID",
    "PASSKEY_RP_ORIGIN",
)

FIRST = "JWT_SECRET"
BILLING = "STRIPE_SECRET_KEY"
SECOND = "TOTP_ENCRYPTION_KEY"


def made_up(name: str, side: str = "same") -> str:
    """A distinctive fake value that is easy to search for in any output."""
    return "mu~" + side + "~" + name.lower() + "~9Qx"


def all_made_up(side: str = "same") -> dict[str, str]:
    return {name: made_up(name) for name in sp.BUILTIN_NAMES} | {FIRST: made_up(FIRST, side)}


def write_env(path: Path, mapping: dict[str, str], quote: str = "") -> Path:
    lines = ["# made-up settings for a test"]
    lines += [name + "=" + quote + mapping[name] + quote for name in mapping]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def run_main(argv, environ=None, salt=SALT):
    out, err = io.StringIO(), io.StringIO()
    code = sp.main(argv, environ=environ or {}, stdin=io.StringIO(salt + "\n"), stdout=out, stderr=err)
    return code, out.getvalue(), err.getvalue()


class SecretParityTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="parity-test-"))
        self.seen: list[str] = []
        self.values: set[str] = set()

    def tearDown(self):
        shutil.rmtree(self.dir, ignore_errors=True)

    # -- helpers -------------------------------------------------------------
    def fingerprint(self, server, mapping, *, salt=SALT, environ=None, extra=()):
        # "" is inside every string, so only non-empty values are searched for.
        self.values.update(value for value in mapping.values() if value)
        self.values.update(value for value in (environ or {}).values() if value)
        env_path = write_env(self.dir / (server + ".env"), mapping)
        out_path = self.dir / (server + ".json")
        argv = ["--env-file", str(env_path), "--server-name", server, "--out", str(out_path), *extra]
        code, out, err = run_main(argv, environ=environ, salt=salt)
        self.seen += [out, err]
        self.assertEqual(code, 0, err)
        text = out_path.read_text(encoding="utf-8")
        self.seen.append(text)
        return out_path, json.loads(text)

    def compare(self, path_a, path_b):
        code, out, err = run_main(["--compare", str(path_a), str(path_b)])
        self.seen += [out, err]
        return code, out, err

    def assert_no_value_seen(self):
        self.assertTrue(self.values)
        for text in self.seen:
            for value in self.values:
                self.assertNotIn(value, text)
                self.assertNotIn(value.lower(), text.lower())
            self.assertNotIn(SALT, text)

    def marks(self, report):
        return {entry["name"]: entry["mark"] for entry in report["names"]}

    # -- the name list -------------------------------------------------------
    def test_builtin_names_have_no_duplicates_and_cover_both_lists(self):
        names = sp.BUILTIN_NAMES
        self.assertEqual(len(names), len(set(names)))
        for name in SIX_SHARED:
            self.assertIn(name, names)
        for name in WIDER_NAMES:
            self.assertIn(name, names)
        self.assertEqual(len(WIDER_NAMES), 25)
        self.assertEqual(len(names), 26)

    def test_mark_is_truncated_hmac_sha256_of_the_value(self):
        value = made_up(FIRST)
        expected = hmac.new(SALT.encode(), value.encode(), hashlib.sha256).hexdigest()[:16]
        self.assertEqual(sp.mark_for(SALT, FIRST, value), expected)
        self.assertEqual(sp.mark_for(SALT, FIRST, None), "unset")
        self.assertEqual(sp.mark_for(SALT, FIRST, ""), "empty")

    # -- compare outcomes ----------------------------------------------------
    def test_equal_settings_on_two_servers_compare_equal(self):
        path_a, report_a = self.fingerprint("app1", all_made_up())
        path_b, _ = self.fingerprint("app2", all_made_up())
        code, out, _ = self.compare(path_a, path_b)
        self.assertEqual(code, 0)
        self.assertEqual(out.strip().splitlines(), ["0 of 26 names differ (app1 vs app2)"])
        self.assertEqual(report_a["server"], "app1")
        self.assertRegex(report_a["created_utc"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")
        self.assertEqual(len(report_a["names"]), 26)
        self.assert_no_value_seen()

    def test_one_different_value_is_reported_by_name(self):
        path_a, _ = self.fingerprint("app1", all_made_up("a"))
        path_b, _ = self.fingerprint("app2", all_made_up("b"))
        code, out, _ = self.compare(path_a, path_b)
        self.assertEqual(code, 1)
        self.assertEqual(
            out.strip().splitlines(),
            [FIRST + ": differs", "1 of 26 names differ (app1 vs app2)"],
        )
        self.assert_no_value_seen()

    def test_unset_on_one_side_is_reported(self):
        path_a, _ = self.fingerprint("app1", all_made_up())
        without = all_made_up()
        del without[BILLING]
        path_b, report_b = self.fingerprint("app2", without)
        self.assertEqual(self.marks(report_b)[BILLING], "unset")
        code, out, _ = self.compare(path_a, path_b)
        self.assertEqual(code, 1)
        self.assertIn(BILLING + ": only set on app1", out.splitlines())
        code, out, _ = self.compare(path_b, path_a)
        self.assertIn(BILLING + ": only set on app1", out.splitlines())
        self.assert_no_value_seen()

    def test_empty_differs_from_unset(self):
        with_empty = all_made_up()
        with_empty[SECOND] = ""
        without = all_made_up()
        del without[SECOND]
        path_a, report_a = self.fingerprint("app1", with_empty)
        path_b, _ = self.fingerprint("app2", without)
        path_c, _ = self.fingerprint("app3", dict(with_empty))
        self.assertEqual(self.marks(report_a)[SECOND], "empty")
        code, out, _ = self.compare(path_a, path_b)
        self.assertEqual(code, 1)
        self.assertIn(SECOND + ": differs (empty on app1, unset on app2)", out.splitlines())
        code, out, _ = self.compare(path_a, path_c)
        self.assertEqual(code, 0, out)
        self.assert_no_value_seen()

    def test_files_made_with_different_salts_are_refused(self):
        path_a, _ = self.fingerprint("app1", all_made_up())
        path_b, _ = self.fingerprint("app2", all_made_up(), salt=OTHER_SALT)
        code, out, err = self.compare(path_a, path_b)
        self.assertEqual(code, 2)
        self.assertEqual(out, "")
        self.assertIn("different salts", err)
        self.assert_no_value_seen()

    def test_compare_refuses_the_same_server_twice_and_bad_files(self):
        path_a, report_a = self.fingerprint("app1", all_made_up())
        code, _, err = self.compare(path_a, path_a)
        self.assertEqual(code, 2)
        self.assertIn("both files name the server app1", err)
        broken = self.dir / "broken.json"
        broken.write_text("{not json", encoding="utf-8")
        code, _, err = self.compare(path_a, broken)
        self.assertEqual(code, 2)
        tampered = dict(report_a, server="app2")
        tampered["names"] = [{"name": FIRST, "mark": made_up(FIRST)}]
        self.values.add(made_up(FIRST))
        tampered_path = self.dir / "tampered.json"
        tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
        code, out, err = self.compare(path_a, tampered_path)
        self.assertEqual(code, 2)
        self.assertIn("bad mark entry", err)
        self.assertEqual(out, "")
        self.assert_no_value_seen()

    # -- the salt ------------------------------------------------------------
    def test_short_salt_is_refused_and_nothing_is_written(self):
        out_path = self.dir / "short.json"
        environ = {FIRST: made_up(FIRST)}
        self.values.update(environ.values())
        code, out, err = run_main(["--server-name", "app1", "--out", str(out_path)], environ=environ, salt="x" * 31)
        self.seen += [out, err]
        self.assertEqual(code, 2)
        self.assertIn("shorter than 32", err)
        self.assertFalse(out_path.exists())
        code, out, err = run_main(["--server-name", "app1"], environ=environ, salt="y" * 32)
        self.seen += [out, err]
        self.assertEqual(code, 0, err)
        self.assert_no_value_seen()

    def test_salt_file_gives_the_same_marks_as_standard_input(self):
        salt_path = self.dir / "salt.txt"
        salt_path.write_text(SALT + "\n", encoding="utf-8")
        environ = {FIRST: made_up(FIRST)}
        self.values.update(environ.values())
        code, out_file, err = run_main(["--salt-file", str(salt_path), "--server-name", "app1"], environ=environ, salt="")
        self.assertEqual(code, 0, err)
        code, out_stdin, err = run_main(["--server-name", "app1"], environ=environ)
        self.assertEqual(code, 0, err)
        self.seen += [out_file, out_stdin]
        self.assertEqual(json.loads(out_file)["names"], json.loads(out_stdin)["names"])
        self.assertEqual(json.loads(out_file)["salt_check"], json.loads(out_stdin)["salt_check"])
        self.assert_no_value_seen()

    # -- reading settings ----------------------------------------------------
    def test_environment_wins_over_the_file(self):
        from_env = made_up(FIRST, "env")
        _, report = self.fingerprint("app1", all_made_up("file"), environ={FIRST: from_env})
        self.assertEqual(self.marks(report)[FIRST], sp.mark_for(SALT, FIRST, from_env))
        self.assertNotEqual(self.marks(report)[FIRST], sp.mark_for(SALT, FIRST, made_up(FIRST, "file")))
        self.assert_no_value_seen()

    def test_quoted_values_in_the_file_are_unquoted(self):
        spaced = made_up(FIRST) + " with spaces"
        for quote in ('"', "'"):
            env_path = write_env(self.dir / "quoted.env", {FIRST: spaced, SECOND: made_up(SECOND)}, quote=quote)
            found = sp.read_env_file(str(env_path))
            self.assertEqual(found[FIRST], spaced)
            self.assertEqual(found[SECOND], made_up(SECOND))
        exported = self.dir / "exported.env"
        exported.write_text("export " + FIRST + "=" + made_up(FIRST) + "\n", encoding="utf-8")
        self.assertEqual(sp.read_env_file(str(exported))[FIRST], made_up(FIRST))

    def test_names_file_adds_names(self):
        names_path = self.dir / "names.txt"
        names_path.write_text("# extra\nEXTRA_PARITY_NAME\n\n" + FIRST + "\n", encoding="utf-8")
        extra = ["--names-file", str(names_path)]
        side_a = all_made_up() | {"EXTRA_PARITY_NAME": made_up("EXTRA_PARITY_NAME", "a")}
        side_b = all_made_up() | {"EXTRA_PARITY_NAME": made_up("EXTRA_PARITY_NAME", "b")}
        path_a, report_a = self.fingerprint("app1", side_a, extra=extra)
        path_b, _ = self.fingerprint("app2", side_b, extra=extra)
        self.assertEqual(len(report_a["names"]), 27)
        self.assertEqual(report_a["names"][-1]["name"], "EXTRA_PARITY_NAME")
        code, out, _ = self.compare(path_a, path_b)
        self.assertEqual(code, 1)
        self.assertIn("EXTRA_PARITY_NAME: differs", out.splitlines())
        self.assert_no_value_seen()

    # -- secrecy -------------------------------------------------------------
    def test_values_never_appear_in_outputs_or_error_messages(self):
        # A settings file passed as the names file by mistake: refused by line number only.
        wrong_names = write_env(self.dir / "wrong-names.txt", {FIRST: made_up(FIRST, "names")})
        self.values.add(made_up(FIRST, "names"))
        with self.assertRaises(sp.ParityError) as caught:
            sp.read_names_file(str(wrong_names))
        self.seen.append(str(caught.exception))
        code, out, err = run_main(["--names-file", str(wrong_names), "--server-name", "app1"])
        self.seen += [out, err]
        self.assertEqual(code, 2)
        # A settings file that is not UTF-8: refused by path only.
        broken = self.dir / "broken.env"
        broken.write_bytes(FIRST.encode() + b"=" + made_up(FIRST, "bytes").encode() + b"\xff\xfe\n")
        self.values.add(made_up(FIRST, "bytes"))
        with self.assertRaises(sp.ParityError) as caught:
            sp.read_env_file(str(broken))
        self.seen.append(str(caught.exception))
        # A value that cannot be encoded: refused by name only, without a chained exception.
        odd = made_up(FIRST, "odd") + "\ud800"
        self.values.add(made_up(FIRST, "odd"))
        with self.assertRaises(sp.ParityError) as caught:
            sp.mark_for(SALT, FIRST, odd)
        self.assertIn(FIRST, str(caught.exception))
        self.assertIsNone(caught.exception.__context__)
        self.assertIsNone(caught.exception.__cause__)
        self.seen.append(str(caught.exception))
        code, out, err = run_main(["--server-name", "app1"], environ={FIRST: odd})
        self.seen += [out, err]
        self.assertEqual(code, 2)
        self.assertIn(FIRST, err)
        # The normal flow: both files, the compare output and the confirmation lines.
        path_a, _ = self.fingerprint("app1", all_made_up("a"))
        path_b, _ = self.fingerprint("app2", all_made_up("b"))
        self.compare(path_a, path_b)
        self.assertGreater(len(self.seen), 8)
        self.assert_no_value_seen()

    # -- the output file -----------------------------------------------------
    def test_out_file_is_not_world_readable(self):
        out_path, _ = self.fingerprint("app1", all_made_up())
        self.assertTrue(out_path.is_file())
        if os.name == "nt":
            self.skipTest("Windows has no POSIX permission bits; the 0600 mode is checked on Linux only")
        mode = stat.S_IMODE(out_path.stat().st_mode)
        self.assertEqual(mode & 0o077, 0, oct(mode))

    def test_existing_out_file_is_never_overwritten(self):
        target = self.dir / "settings.env"
        original = FIRST + "=" + made_up(FIRST) + "\n"
        target.write_text(original, encoding="utf-8")
        self.values.add(made_up(FIRST))
        code, out, err = run_main(["--env-file", str(target), "--server-name", "app1", "--out", str(target)])
        self.seen += [out, err]
        self.assertEqual(code, 2)
        self.assertIn("already exists", err)
        self.assertEqual(target.read_text(encoding="utf-8"), original)
        self.assert_no_value_seen()

    # -- the real command line ----------------------------------------------
    def test_command_line_end_to_end(self):
        base_env = {name: text for name, text in os.environ.items() if name not in sp.BUILTIN_NAMES}
        reports = []
        for server, side in (("app1", "a"), ("app2", "b")):
            env_path = write_env(self.dir / (server + ".env"), all_made_up(side))
            self.values.update(all_made_up(side).values())
            out_path = self.dir / (server + ".json")
            done = subprocess.run(
                [sys.executable, "-I", str(SCRIPT), "--env-file", str(env_path), "--server-name", server, "--out", str(out_path)],
                input=SALT + "\n", capture_output=True, text=True, env=base_env, timeout=60,
            )
            self.seen += [done.stdout, done.stderr, out_path.read_text(encoding="utf-8")]
            self.assertEqual(done.returncode, 0, done.stderr)
            reports.append(str(out_path))
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--compare", *reports],
            capture_output=True, text=True, env=base_env, timeout=60,
        )
        self.seen += [done.stdout, done.stderr]
        self.assertEqual(done.returncode, 1)
        self.assertEqual(done.stdout.splitlines(), [FIRST + ": differs", "1 of 26 names differ (app1 vs app2)"])
        done = subprocess.run(
            [sys.executable, "-I", str(SCRIPT), "--server-name", "app1"],
            input="too-short\n", capture_output=True, text=True, env=base_env, timeout=60,
        )
        self.seen += [done.stdout, done.stderr]
        self.assertEqual(done.returncode, 2)
        self.assert_no_value_seen()


if __name__ == "__main__":
    unittest.main()
