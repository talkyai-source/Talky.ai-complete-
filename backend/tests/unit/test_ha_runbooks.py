"""Every local command and link in the role runbooks must resolve."""
from pathlib import Path
import re
import shlex
import unittest

ROOT = Path(__file__).resolve().parents[3]
GUIDES = ROOT / "docs/ha"


class Runbooks(unittest.TestCase):
    def test_operational_pages_and_relative_links(self):
        expected = {
            "README", "certificates", "lab-phase1", "move-1-database",
            "move-2-phones-and-dns", "deploy-by-role", "drill-app", "drill-sip", "drill-sip-edge",
            "drill-db-primary", "drill-redis-failover", "drill-restore",
        }
        index = (GUIDES / "README.md").read_text(encoding="utf-8")
        for name in expected:
            path = GUIDES / (name + ".md")
            page = path.read_text(encoding="utf-8")
            if name != "README":
                self.assertIn(f"]({path.name})", index)
            if name.startswith("drill-"):
                self.assertIn("**Pass**", page)
                self.assertIn("**Abort**", page)
            for link in re.findall(r"\]\(([^)#]+)(?:#[^)]*)?\)", page):
                if "://" not in link:
                    self.assertTrue((GUIDES / link).resolve().is_file(), (name, link))

    def test_shared_state_switches_have_operator_instructions(self):
        page = (GUIDES / "move-2-phones-and-dns.md").read_text(encoding="utf-8")
        for setting in (
            "TALKY_MULTI_SERVER=true", "TELEPHONY_OWNERSHIP_STRICT=true",
            "TELEPHONY_STANDBY_RETRY_FOREVER=true", "TELEPHONY_STANDBY_CALL_ROUTE_GATE=true",
            "TELEPHONY_PJSIP_APPLY_MODE=reconciler", "RECORDING_SPOOL_MACHINE_LOCAL=true",
            "NUMBER_REQUEST_DOCUMENTS_BACKEND=s3", "ASSISTANT_PROPOSALS_BACKEND=redis",
            "ASK_AI_SHARED_BUDGETS=true", "CAMPAIGN_TEST_MAX_CONCURRENT=4",
            "ASK_AI_MAX_SESSIONS=10", "PG_ADAPTER_REUSE_CONNECTIONS=true",
            "DATABASE_TLS_REQUIRED=true", "DATABASE_REQUIRE_RESTRICTED_ROLE=true",
            "REDIS_URL", "RATE_LIMIT_STORAGE_URI",
        ):
            self.assertIn(f"`{setting}`", page)

    def test_operational_commands_exist(self):
        checked = set()
        for guide in GUIDES.glob("*.md"):
            for block in re.findall(r"\x60{3}bash\n(.*?)\x60{3}", guide.read_text(encoding="utf-8"), re.S):
                cwd = ROOT
                for line in block.replace("\\\n", " ").splitlines():
                    args = shlex.split(line, comments=True)
                    while args and "=" in args[0]:
                        args.pop(0)
                    if args and args[0] == "cd":
                        cwd = (cwd / args[1]).resolve()
                        self.assertTrue(cwd.is_relative_to(ROOT) and cwd.is_dir(), (guide.name, line))
                        continue
                    if not args or args[0] not in ("python", "python3", "bash", "sh"):
                        continue
                    entry = args[1]
                    if entry.startswith("/"):
                        continue
                    file = (cwd / entry).resolve()
                    self.assertTrue(file.is_relative_to(ROOT) and file.is_file(), (guide.name, entry))
                    checked.add(file.name)
                    if file.suffix == ".py":
                        code = file.read_text(encoding="utf-8")
                        for option in args[2:]:
                            if option.startswith("--"):
                                self.assertIn(option, code, (guide.name, entry, option))
        self.assertTrue({"cutover.py", "install-role-services.sh", "lab.py", "deploy_by_role.sh",
                         "copy_local_media_to_object_storage.py", "pitr.py", "wal_offhost.py"} <= checked)


if __name__ == "__main__":
    unittest.main()
