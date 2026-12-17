"""Render both fresh SIP nodes without privileges, Asterisk, or a network."""
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import tempfile
import unittest

HA = Path(__file__).resolve().parents[3] / "infra/ha"
SIP = HA / "phone/sip"
EXAMPLE = HA / "inventory.example"
RENDER = runpy.run_path(str(HA / "render.py"))
BASH = "C:/Program Files/Git/bin/bash.exe" if os.name == "nt" else shutil.which("bash")


class SipNodeTests(unittest.TestCase):
    def test_includes_are_paths_and_settings_are_unique(self):
        mine = EXAMPLE / "21-sip-node.env"
        load = RENDER["load_inventory"]
        self.assertEqual(set(load(mine)), {"SIP_ARI_USERS_FILE", "SIP_PLATFORM_CONTACT_FILE"})
        for fragment in EXAMPLE.glob("*.env"):
            if fragment != mine:
                self.assertFalse(set(load(mine)) & set(load(fragment)))
        for value in load(mine).values():
            self.assertRegex(value, r"^/etc/talky/secrets/[a-z-]+\.conf$")

    @unittest.skipUnless(BASH and Path(BASH).is_file(), "requires Bash")
    def test_stage_each_server_and_refuse_overwrite(self):
        inventory = RENDER["load_inventory"](EXAMPLE)
        with tempfile.TemporaryDirectory() as base:
            for node in ("sip1", "sip2"):
                out = Path(base) / node
                cmd = [BASH, (SIP / "setup-asterisk-ha.sh").as_posix(), EXAMPLE.as_posix(), node, out.as_posix()]
                env = dict(os.environ, PYTHON=Path(sys.executable).as_posix())
                result = subprocess.run(cmd, env=env, text=True, capture_output=True, timeout=45)
                self.assertEqual(result.returncode, 0, result.stderr)
                settings = dict(line.split("=", 1) for line in (out / "sip.env").read_text().splitlines())
                self.assertEqual(settings["TALKY_SIP_NODE_IP"], inventory[node.upper() + "_PRIVATE_IP"])
                self.assertEqual(settings["TALKY_SIP_APP_PEERS"].split(","),
                                 [inventory["APP1_PRIVATE_IP"], inventory["APP2_PRIVATE_IP"]])
                self.assertEqual(settings["SIP_RECONCILE_STAMP_FILE"], inventory["SIP_RECONCILE_STAMP_FILE"])
                self.assertIn("bindaddr=" + inventory["ACTIVE_ASTERISK_IP"], (out / "http.conf").read_text())
                self.assertIn("#include " + inventory["SIP_ARI_USERS_FILE"], (out / "ari.conf").read_text())
                self.assertIn("#include " + inventory["SIP_PLATFORM_CONTACT_FILE"], (out / "pjsip.conf").read_text())
                self.assertNotIn("password=", (out / "ari.conf").read_text())
                self.assertNotEqual(subprocess.run(cmd, env=env, capture_output=True, timeout=10).returncode, 0)


if __name__ == "__main__":
    unittest.main()
