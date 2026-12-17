"""Exercise receipt, rollback, extraction refusal and reduced status output."""
from contextlib import nullcontext, redirect_stdout
from hashlib import sha256
import importlib.util
import io
import json
import os
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[3] / "infra/ha/phone/edge/receive_inventory.py"
spec = importlib.util.spec_from_file_location("receive_inventory", SCRIPT)
receiver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(receiver)
real_mi = receiver.mi


def archive(tables, other=()):
    stream = io.BytesIO()
    receipt = (sha256(tables["address"] + tables["registrant"]).hexdigest() + "\n").encode()
    with tarfile.open(fileobj=stream, mode="w") as bundle:
        for name, data in [*tables.items(), ("inventory.sha256", receipt), *other]:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            bundle.addfile(info, io.BytesIO(data))
    stream.seek(0)
    return stream


class EdgeReceiver(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.target = root / "tables"
        schemas = root / "schema"
        self.target.mkdir()
        schemas.mkdir()
        self.tables = {}
        for name in receiver.TABLES:
            schema = name.encode() + b"(string)\n"
            (schemas / name).write_bytes(schema)
            (self.target / name).write_bytes(schema + b"old\n")
            self.tables[name] = schema + b"new\n"
        self.receipt = self.target / "inventory.sha256"
        self.receipt.write_bytes(b"old\n")
        self.enterContext(patch.object(receiver, "SCHEMAS", schemas))
        if os.name == "nt":
            self.enterContext(patch.object(receiver, "exclusive", return_value=nullcontext()))
        self.request = self.enterContext(patch.object(receiver, "mi", return_value=b"OK"))

    def assert_previous(self):
        for name in receiver.TABLES:
            self.assertTrue((self.target / name).read_bytes().endswith(b"old\n"))

    def test_paired_reload_and_unchanged_fast_path(self):
        for _ in range(2):
            receiver.receive(archive(self.tables), self.target)
        self.assertEqual([c.args[0] for c in self.request.call_args_list], ["address_reload", "reg_reload"])
        for name, data in self.tables.items():
            self.assertEqual((self.target / name).read_bytes(), data)
        self.assertEqual(len(self.receipt.read_bytes()), 65)

    def test_partial_reload_restores_both_before_acknowledging(self):
        self.request.side_effect = [b"OK", RuntimeError(), b"OK", b"OK"]
        with self.assertRaises(RuntimeError):
            receiver.receive(archive(self.tables), self.target)
        self.assert_previous()
        self.assertEqual(self.request.call_count, 4)
        self.assertEqual(self.receipt.read_bytes(), b"old\n")

    def test_rollback_error_leaves_no_success_receipt(self):
        self.request.side_effect = RuntimeError()
        with self.assertRaises(RuntimeError):
            receiver.receive(archive(self.tables), self.target)
        self.assert_previous()
        self.assertFalse(self.receipt.exists())

    def test_bad_schema_duplicate_and_traversal_leave_both_tables_alone(self):
        for stream in [archive(dict(self.tables, address=b"other\n")),
                       archive(self.tables, [("address", b"twice")]),
                       archive(self.tables, [("../outside", b"bad")])]:
            with self.assertRaises(ValueError):
                receiver.receive(stream, self.target)
            self.assert_previous()
        self.request.assert_not_called()
        self.assertFalse((self.target.parent / "outside").exists())

    def test_forced_command_never_echoes_private_attributes(self):
        previous_mask = os.umask(0o077)
        self.addCleanup(os.umask, previous_mask)
        row = dict(AOR="sip:1001@example.com", state="REGISTERED_STATE", enabled="yes", private="hidden")
        self.request.return_value = json.dumps({"Records": [row]}).encode()
        output = io.StringIO()
        with patch.dict(os.environ, SSH_ORIGINAL_COMMAND="registration-state"), redirect_stdout(output):
            receiver.main()
        self.assertEqual(set(json.loads(output.getvalue())[0]), {"AOR", "state", "enabled"})
        with patch.dict(os.environ, SSH_ORIGINAL_COMMAND="unexpected"):
            with self.assertRaises(ValueError):
                receiver.main()

    def test_silent_or_negative_reload_is_not_an_acknowledgement(self):
        with patch.object(receiver.subprocess, "run") as run:
            for response in (b"", b'{"error":"reload refused"}', b"unknown"):
                run.return_value.stdout = response
                with self.assertRaises(RuntimeError):
                    real_mi("reg_reload")


if __name__ == "__main__":
    unittest.main()
