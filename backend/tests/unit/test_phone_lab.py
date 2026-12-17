"""Offline fixtures for the isolated lab evidence checks."""
from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("lab", ROOT / "infra/ha/phone/lab/lab.py")
lab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lab)


class Evidence(unittest.TestCase):
    def test_both_packet_directions_and_correct_session(self):
        spec = lab.session_spec("test", "10.10.1.31", 32001, "10.10.1.20", 12000)
        stats = dict(session_id="test", config_digest=spec["config_digest"], packets_in=60, packets_out=0)
        self.assertFalse(lab.flowing(stats, spec))
        self.assertTrue(lab.flowing(dict(stats, packets_out=50), spec))
        with self.assertRaises(ValueError):
            lab.flowing(dict(stats, session_id="stale"), spec)

    def test_not_loopback_or_same_host(self):
        for other in ("127.0.0.1", "10.10.1.31"):
            with self.assertRaises(ValueError):
                lab.session_spec("test", "10.10.1.31", 32001, other, 12000)

    def test_both_directions_recent_spare_only(self):
        now = datetime.now(timezone.utc)
        aor = "sip:lab@example.com"
        row = dict(AOR=aor, state="REGISTERED_STATE", enabled="yes")
        sample = dict(answered=True, via_edge=True, heard_at_origin=True, heard_at_destination=True,
                      ended_utc=now.isoformat())
        evidence = dict(spare_line_only=True, aor=aor, calls=[
            dict(sample, direction="inbound", call_digest="a" * 64),
            dict(sample, direction="outbound", call_digest="b" * 64),
        ])
        lab.document_calls([row], aor, evidence, now)
        for entries in ([], [row, row], [dict(row, state="REGISTERING_STATE")]):
            with self.assertRaises(ValueError):
                lab.document_calls(entries, aor, evidence, now)
        with self.assertRaises(ValueError):
            lab.document_calls([row], aor, evidence, now + timedelta(hours=1))
        evidence["calls"][1]["heard_at_destination"] = False
        with self.assertRaises(ValueError):
            lab.document_calls([row], aor, evidence, now)

    def test_read_only_probes(self):
        shell = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")
        if not shell or not Path(shell).exists():
            self.skipTest("needs bash")
        with tempfile.TemporaryDirectory() as temp:
            stub = Path(temp) / "curl"
            stub.write_text('#!/bin/bash\necho "$*" >> queries\nprintf %s "$RESULT"\n', newline="\n")
            stub.chmod(0o755)
            script = ROOT / "backend/deploy/roles/lab_checks.sh"
            for result in ("200", "503", "302"):
                env = dict(os.environ, TALKY_LAB_PRIVATE_IP="10.10.1.31",
                           TALKY_LAB_PUBLIC_NAME="api.example.com", RESULT=result)
                process = subprocess.run([shell, "-c", 'PATH="$PWD:$PATH"; exec bash "$1"', "run",
                                          script.as_posix()], env=env, cwd=temp, capture_output=True, timeout=15)
                self.assertEqual(process.returncode == 0, result == "200")
            self.assertEqual(len((Path(temp) / "queries").read_text().splitlines()), 5)


if __name__ == "__main__":
    unittest.main()
