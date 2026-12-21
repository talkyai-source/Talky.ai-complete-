"""Exercise the certificate scripts offline with temporary files only."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SCRIPTS = Path(__file__).resolve().parents[2] / "deploy/infra/letsencrypt"
if os.name == "nt":
    SHELL = next((str(p) for p in (
        Path(os.getenv("ProgramFiles", "C:/Program Files")) / "Git/bin/bash.exe",
        Path.home() / "AppData/Local/Programs/Git/bin/bash.exe",
    ) if p.is_file()), None)
else:
    SHELL = shutil.which("sh")


@unittest.skipUnless(SHELL, "requires Git Bash on Windows or POSIX sh")
class CertificateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.env = dict(os.environ, NGINX_BIN="./check", SYSTEMCTL_BIN="./reload",
                        PRIVATE_SAMPLE="do-not-echo", OPENSSL_BIN="openssl")
        for name in ("check", "reload"):
            stub = self.root / name
            stub.write_text(
                '#!/bin/sh\necho "' + name + ' $*" >> calls\n'
                'echo "$PRIVATE_SAMPLE" >&2\nexit "$' + name.upper() + '_EXIT"\n',
                encoding="utf-8", newline="\n",
            )
            stub.chmod(0o700)
        self.env.update(CHECK_EXIT="0", RELOAD_EXIT="0")

    def invoke(self, script, *args):
        proc = subprocess.run(
            [SHELL, (SCRIPTS / script).as_posix(), *args],
            cwd=self.root, env=self.env, capture_output=True, text=True, timeout=20,
        )
        self.assertNotIn(self.env["PRIVATE_SAMPLE"], proc.stdout + proc.stderr)
        return proc

    def hook(self, expected, success):
        proc = self.invoke("reload-nginx-hook.sh")
        self.assertEqual(proc.returncode == 0, success, proc.stderr)
        self.assertEqual((self.root / "calls").read_text().splitlines(), expected)
        self.assertEqual(len((proc.stdout + proc.stderr).splitlines()), 1)

    def test_order(self):
        self.hook(["check -t", "reload reload nginx"], True)

    def test_bad_config(self):
        self.env["CHECK_EXIT"] = "1"
        self.hook(["check -t"], False)

    def test_failed_reload(self):
        self.env["RELOAD_EXIT"] = "1"
        self.hook(["check -t", "reload reload nginx"], False)

    def test_refuses_unusable_inputs(self):
        (self.root / "privkey.pem").write_text("invalid")
        for name, reason in [("privkey.pem", "expected a public"),
                             ("cert.pem", "unavailable")]:
            proc = self.invoke("check-cert-pair.sh", name)
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn(reason, proc.stderr)
        for days in ("-1", "1+2", "999999", "08"):
            proc = self.invoke("check-cert-pair.sh", "--min-days", days, "cert.pem")
            self.assertNotEqual(proc.returncode, 0)
            self.assertIn("usage", proc.stderr)

    def test_real_public_certificate(self):
        subprocess.run(
            [SHELL, "-c", "openssl req -x509 -newkey rsa:2048 -nodes -days 3 "
             "-subj '/CN=api.example.com' -addext 'subjectAltName=DNS:api.example.com' "
             "-keyout /dev/null -out fullchain.pem"],
            cwd=self.root, env=dict(self.env, MSYS2_ARG_CONV_EXCL="/CN="), check=True, capture_output=True, timeout=25,
        )
        proc = self.invoke("check-cert-pair.sh", "fullchain.pem", "--min-days", "1")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertRegex(proc.stdout, r"^names=DNS:api\.example\.com \| expires=.+ GMT \| sha256=(?:[0-9A-F]{2}:){31}[0-9A-F]{2}\n$")
        short = self.invoke("check-cert-pair.sh", "--min-days", "4", "fullchain.pem")
        self.assertNotEqual(short.returncode, 0)
        self.assertEqual(short.stdout, proc.stdout)
        self.assertIn("minimum remaining lifetime", short.stderr)
        cert = self.root / "fullchain.pem"
        content = cert.read_bytes().replace(b"\r\n", b"\n")
        for ending in (b"\n", b"\r\n"):
            cert.write_bytes(content.replace(b"\n", ending))
            checked = self.invoke("check-cert-pair.sh", "fullchain.pem", "--min-days", "1")
            self.assertEqual(checked.returncode, 0, checked.stderr)
            self.assertEqual(checked.stdout, proc.stdout)
        cert.write_bytes(content.split(b"-----END CERTIFICATE-----")[0])
        partial = self.invoke("check-cert-pair.sh", "fullchain.pem")
        self.assertNotEqual(partial.returncode, 0)
        self.assertEqual(partial.stdout, "")


if __name__ == "__main__":
    unittest.main()
