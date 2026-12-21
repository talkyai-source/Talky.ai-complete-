"""Stage real role files without touching the machine's service manager."""
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
INSTALL = ROOT / "backend/systemd/roles/install-role-services.sh"
AUDIT = ROOT / "backend/deploy/roles/verify-role-timers.sh"
BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


@unittest.skipUnless(BASH and Path(BASH).exists(), "needs a POSIX shell")
class Install(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.role = self.base / "role.env"
        self.stage = self.base / "new"
        self.units = self.stage / "etc/systemd/system"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("TALKY_")}
        self.env.update(PYTHON=Path(sys.executable).as_posix(), TALKY_ROLE_FILE=self.role.as_posix())
        stub = self.base / "systemctl"
        stub.write_text('#!/bin/bash\necho "$*" >> calls\n'
                        'case "$1" in is-enabled|is-active) grep -Fxq "$3" timers ;; *) exit 80 ;; esac\n',
                        newline="\n")
        stub.chmod(0o755)

    def shell(self, script, *args):
        return subprocess.run([BASH, "-c", 'export PATH="$PWD:$PATH"; exec bash "$@"', "launch",
                               script.as_posix(), *args], cwd=self.base, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def install(self, role=None, singleton="no", extra="", expect=True):
        if role:
            self.role.write_text(f"TALKY_SERVER_ROLES={role}\nTALKY_SERVER_NAME={role}1\n"
                                 f"TALKY_SINGLETON={singleton}\nTALKY_PRIVATE_IP=10.10.1.31\n"
                                 "TALKY_DEPS_MODE=network\n" + extra, newline="\n")
        result = self.shell(INSTALL, "--stage", self.stage.as_posix(), "--role-file", self.role.as_posix(),
                            "--inventory", (ROOT / "infra/ha/inventory.example").as_posix())
        self.assertEqual(result.returncode == 0, expect, result.stderr)
        self.assertFalse((self.base / "calls").exists())
        if not expect:
            self.assertFalse(self.stage.exists())
            return
        self.assertTrue((self.units / "talky-healthwatch.timer").exists())
        self.assertTrue((self.units / "talky-notify@.service").exists())
        self.assertFalse((self.units / "talky.target").exists())
        self.assertFalse((self.units / "talky-trunk-status.timer").exists())
        self.assertNotIn("enable talky-migrate", result.stdout)
        self.assertNotIn("enable talky-inbound-synthetic", result.stdout)
        return result.stdout

    def test_no_role_all_unknown_refused(self):
        self.install(expect=False)
        self.install("all", expect=False)
        self.install("bad", expect=False)

    def test_app_without_singletons(self):
        self.install("app")
        self.assertFalse((self.units / "talky-voice-worker.service").exists())
        self.assertFalse((self.units / "talky-cleanup.timer").exists())
        self.assertTrue((self.units / "talky-support-jobs.service.d/30-pool.conf").exists())
        self.assertIn("After=network-online.target haproxy.service",
                      (self.units / "nginx.service.d/30-private.conf").read_text())
        self.assertNotIn("voice-worker", (self.units / "talky-app.target").read_text())
        self.assertIn("127.0.0.1:8010", (self.units / "talky-dialer-worker.service.d/30-talky-call-owner.conf").read_text())
        for name in ("api", "api-web"):
            directory = self.units / f"talky-{name}.service.d"
            self.assertNotIn("asterisk", (directory / "15-no-asterisk.conf").read_text().lower())
            self.assertNotIn("docker", (directory / "20-remote-deps.conf").read_text())

    def test_app_with_singletons(self):
        self.install("app", "yes", "TALKY_MEDIA_MIGRATED=yes\n")
        for unit in ("talky-voice-worker.service", "talky-cleanup.timer", "talky-model-catalog.timer",
                     "talky-recording-discrepancy.timer", "talky-migrate.service.d/30-migration.conf"):
            self.assertTrue((self.units / unit).exists())

    def test_db(self):
        self.install("db", extra="TALKY_WAL_OFFHOST=yes\n")
        source = (self.units / "talky-db-backup.service").read_text()
        self.assertNotIn("docker.service", source)
        self.assertIn("TALKY_PG_MODE=host", source)
        self.assertTrue((self.units / "talklee-db-backup-health.service.d/30-backup-role.conf").exists())
        self.assertTrue((self.units / "talky-wal-publish.timer").exists())
        self.assertFalse((self.units / "talky-api.service").exists())

    def test_sip(self):
        self.install("sip")
        self.assertTrue((self.units / "talky-trunk-status.service.d/30-active.conf").exists())
        self.assertTrue((self.units / "talky-asterisk-reconcile.timer").exists())
        self.assertTrue((self.units / "talky-transfer-cleanup.timer").exists())
        self.assertFalse((self.units / "talky-inbound-synthetic.timer").exists())
        self.assertFalse((self.units / "talky-db-backup.service").exists())

    def test_edge_and_timer_audit(self):
        self.install("edge")
        self.assertEqual([p.name for p in self.units.glob("*.timer")], ["talky-healthwatch.timer"])
        timers = self.base / "timers"
        timers.write_text("talky-healthwatch.timer\n", newline="\n")
        result = self.shell(AUDIT)
        self.assertEqual(result.returncode, 0, result.stderr)
        timers.write_text("talky-cleanup.timer\n", newline="\n")
        self.assertNotEqual(self.shell(AUDIT).returncode, 0)


if __name__ == "__main__":
    unittest.main()
