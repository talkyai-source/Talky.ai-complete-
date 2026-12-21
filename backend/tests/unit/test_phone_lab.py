"""Offline fixtures for the isolated lab evidence checks."""
from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

ROOT = Path(__file__).resolve().parents[3]
SPEC = importlib.util.spec_from_file_location("lab", ROOT / "infra/ha/phone/lab/lab.py")
lab = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(lab)


class EchoSetup(unittest.IsolatedAsyncioTestCase):
    async def test_refused_bridge_leaves_call_unanswered_and_releases_media(self):
        probe = lab.Lab.__new__(lab.Lab)
        probe.base, probe.login = "http://example.test", None
        probe.client = MagicMock()
        stream = probe.client.ws_connect.return_value.__aenter__.return_value
        stream.receive_json = AsyncMock(return_value={
            "type": "StasisStart", "args": ["lab-echo"], "channel": {"id": "caller"},
        })
        requests = []

        async def request(method, path, **kwargs):
            requests.append((method, path))
            if path == "/bridges/echo/addChannel":
                self.assertEqual(kwargs["params"]["channel"], "caller,media")
                raise OSError("bridge unavailable")
            if path.endswith("/variable"):
                variable = kwargs["params"]["variable"]
                return {"value": "10.10.1.20" if variable.endswith("ADDRESS") else "12000"}
            return {"id": "echo" if path == "/bridges" else "media"}

        probe.request = request
        settings = {"ASTERISK_GATEWAY_RTP_IP": "10.10.1.31", "TALKY_LAB_RTP_SOURCE_IP": "10.10.1.20"}
        with patch.dict(os.environ, settings), self.assertRaisesRegex(OSError, "bridge unavailable"):
            await probe.echo(32000)
        self.assertNotIn(("POST", "/channels/caller/answer"), requests)
        self.assertEqual(requests[-3:], [
            ("POST", "/v1/sessions/stop"), ("DELETE", "/channels/media"), ("DELETE", "/bridges/echo"),
        ])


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
