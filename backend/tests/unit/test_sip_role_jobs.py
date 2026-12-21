"""The standby does no active-only work and a deferral is not a fresh apply."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SIP = Path(__file__).resolve().parents[3] / "infra/ha/phone/sip"
BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


@unittest.skipUnless(BASH and Path(BASH).is_file(), "requires Bash")
class SipJobs(unittest.TestCase):
    def test_stamp_only_after_success(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)
            (root / "deploy").mkdir()
            script = root / "deploy/asterisk-reconcile-on-drift.sh"
            receipt = root / "run/stamp"
            for result, code, fresh in (
                ("", 0, True),
                ("check deferred (busy)", 0, False),
                ("call plan differs\napply deferred (active channels)", 0, False),
                ("unknown response", 0, False),
                ("call plan differs\napplied (empty)", 0, True),
                ("applied (partial)", 2, False),
            ):
                receipt.unlink(missing_ok=True)
                script.write_text(f"echo '{result}'\nexit {code}\n", encoding="utf-8", newline="\n")
                child = self._run_stamp(root)
                self.assertEqual(child.returncode, code, child.stderr)
                self.assertEqual(receipt.exists(), fresh, result)

    @staticmethod
    def _run_stamp(root):
        return subprocess.run(
            [BASH, "-c", 'export TALKY_BACKEND_DIR="$PWD" SIP_RECONCILE_STAMP_FILE="$PWD/run/stamp"; bash "$1"',
             "_", (SIP / "bin/talky-reconcile-stamp").as_posix()],
            capture_output=True, timeout=10, cwd=root,
        )

    def test_exact_ip_on_active_server_only(self):
        with tempfile.TemporaryDirectory() as base:
            root = Path(base)
            fake = root / "ip"
            fake.write_text("#!/bin/sh\necho '2: eth1 inet 10.10.1.20/32 scope global'\n",
                            encoding="utf-8", newline="\n")
            fake.chmod(0o755)
            for ip, expected in [("10.10.1.20", 0), ("10.10.1.2", 1), ("", 1)]:
                child = subprocess.run(
                    [BASH, "-c", 'export PATH="$PWD:$PATH"; bash "$1"', "_", (SIP / "bin/talky-holds-ip").as_posix()],
                    env=dict(os.environ, ACTIVE_ASTERISK_IP=ip), cwd=root, capture_output=True, timeout=10,
                )
                self.assertEqual(child.returncode, expected, child.stderr)


if __name__ == "__main__":
    unittest.main()
