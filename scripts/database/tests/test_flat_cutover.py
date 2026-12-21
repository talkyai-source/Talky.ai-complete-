"""Cutover safety tests using synthetic COPY streams and a fake target."""
import hashlib
import json
from pathlib import Path
import sys
from unittest.mock import MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import cutover
from flat_inventory import inventory, read_target
from recovery import RecoveryError, TABLES


def archive():
    rows = [b"SET statement_timeout = 0;"]
    for table in TABLES:
        rows.extend([f"COPY public.{table} (id) FROM stdin;".encode(), b"1", b"2", b"\\."])
    return rows + [b"COPY public.alembic_version (version_num) FROM stdin;", b"rev1", b"\\."]


def test_reads_count_and_heads_from_copy():
    assert inventory(archive()) == {
        "table_counts": {**dict.fromkeys(TABLES, 2), "alembic_version": 1},
        "heads": ["rev1"],
    }


@pytest.mark.parametrize("rows", [
    archive()[:-1], archive()[5:], archive() + archive(),
    archive() + [b"INSERT INTO public.calls VALUES ('x');"],
    archive() + [b"COPY unexpected.calls (id) FROM stdin;"],
    archive()[:-2] + [b"not a head", b"\\."],
])
def test_unsupported_incomplete_or_duplicate_archive(rows):
    with pytest.raises(RecoveryError):
        inventory(rows)


def test_target_missing_table_filtered_count_and_mismatched_head_fail():
    expected = inventory(archive())
    pg = MagicMock()
    for actual in [dict(expected, heads=["different"]), dict(expected, table_counts={})]:
        pg.json.side_effect = [list(expected["table_counts"]), actual]
        with pytest.raises(RecoveryError, match="counts"):
            read_target(pg, object(), "db", expected)
        assert "SET LOCAL row_security = off" in pg.json.call_args.args[1]
    pg.json.side_effect = [["calls"]]
    with pytest.raises(RecoveryError, match="lists"):
        read_target(pg, object(), "db", expected)


@pytest.fixture
def move(tmp_path, monkeypatch):
    dump = tmp_path / "talky-20261010T090000Z.dump"
    dump.write_bytes(b"PGDMP" + bytes(100))
    checksum = hashlib.sha256(dump.read_bytes()).hexdigest()
    Path(str(dump) + ".sha256").write_text(f"{checksum}  {dump.name}\n")
    pg = MagicMock()
    pg.sql.return_value = ""
    service = MagicMock()
    service.values = dict(dbname="postgres", host="127.0.0.1", port="55450", sslmode="disable")
    monkeypatch.setattr(cutover.recovery, "cluster_identifier", lambda *_: "200")
    monkeypatch.setattr(cutover.flat_inventory, "read_archive", lambda *_: inventory(archive()))
    monkeypatch.setattr(cutover.flat_inventory, "read_target", lambda *_: inventory(archive()))
    monkeypatch.setattr(cutover.roles_tool, "verify", lambda *a, **kw: {"status": "passed", "checks": {}})
    return dict(pg=pg, service=service, dump=dump, database="fresh_db",
                roles=cutover.roles_tool.Roles("db_owner", "db_app", "db_backup"),
                expected_heads=["rev1"], receipt_path=tmp_path / "receipt.json",
                backup_bypassrls=False, source_id="100", target_id="200", expected_sha256=checksum)


@pytest.mark.parametrize("changes", [
    {"expected_sha256": "0" * 64}, {"target_id": "100"}, {"source_id": "200"},
    {"target_id": "300"}, {"expected_heads": ["stale"]}, {"database": "bad name"},
])
def test_refusal_before_create(move, changes):
    with pytest.raises(RecoveryError):
        cutover.load(**{**move, **changes})
    move["pg"].sql.assert_not_called()
    move["pg"].run.assert_not_called()


def test_existing_target_is_not_replaced(move):
    move["pg"].sql.return_value = "1"
    with pytest.raises(RecoveryError, match="already exists"):
        cutover.load(**move)
    move["pg"].run.assert_not_called()
    assert not json.loads(move["receipt_path"].read_text())["database_retained"]


def test_verified_fresh_load_runs_as_owner_and_persists_counts(move):
    result = cutover.load(**move)
    assert result["status"] == "loaded_and_verified" and result["rows_verified"] == 9
    restore = move["pg"].run.call_args.args[1]
    assert restore[restore.index("--role") + 1] == "db_owner"
    assert "--single-transaction" in restore and "--exit-on-error" in restore
    assert json.loads(move["receipt_path"].read_text()) == result
    assert "DROP " not in str(move["pg"].sql.call_args_list)


def test_failed_restore_never_drops_a_database(move):
    move["pg"].run.side_effect = RecoveryError("restore failed")
    with pytest.raises(RecoveryError, match="restore failed"):
        cutover.load(**move)
    saved = json.loads(move["receipt_path"].read_text())
    assert saved["database_retained"] and saved["status"] == "failed"
    assert "DROP " not in str(move["pg"].sql.call_args_list)
