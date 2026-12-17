#!/usr/bin/env python3
"""Load a checked db-backup.sh flat archive into a new, isolated database.

Compare the independent source and target cluster identifiers from preflight,
verify the approved checksum and schema heads, and compare every public table
with its COPY stream. Never connect to the source or replace an existing target.
An interrupted or unsuccessful load retains the isolated target for inspection.
"""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
import time
import re
import shutil
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
import flat_inventory
from offhost import _flat

import recovery
import roles as roles_tool
from recovery import RecoveryError, identifier


def connection_template(service: recovery.Service, database: str, role: str) -> str:
    values = service.values
    query = "sslmode=" + values["sslmode"]
    if values.get("sslrootcert"):
        query += "&sslrootcert=" + values["sslrootcert"]
    return f"postgresql://{role}:<URL-ENCODED {role} PASSWORD>@{values['host']}:{values['port']}/{database}?{query}"


def _load_staged(pg: recovery.Postgres, service: recovery.Service, dump: Path, database: str,
         roles: roles_tool.Roles, expected_heads: list[str], receipt_path: Path, *,
         backup_bypassrls: bool, receipt: dict, source_id: str, target_id: str) -> dict:
    if not all(re.fullmatch(r"[1-9][0-9]{0,19}", value) for value in (source_id, target_id)):
        raise RecoveryError("invalid cluster identity")
    if source_id == target_id or recovery.cluster_identifier(pg, service) != target_id:
        raise RecoveryError("source or unexpected target cluster")
    expected = flat_inventory.read_archive(pg, dump)
    identifier(database)
    if receipt_path.exists() or receipt_path.is_symlink():
        raise RecoveryError("cut-over receipt already exists")
    if not expected_heads or set(expected["heads"]) != set(expected_heads):
        raise RecoveryError("archive schema heads differ from the approved expected heads")
    if service.values["dbname"] != "postgres":
        raise RecoveryError("target service must name the postgres maintenance database")
    started = time.monotonic()
    result = {"operation": "cutover_load", "started_at": recovery.utcnow(), "database": database,
              "archive_sha256": receipt["sha256"], "snapshot_time": receipt["snapshot_time"],
              "status": "failed", "database_creation": "not_attempted", "source_contacted": False}
    try:
        if pg.sql(service, f"SELECT 1 FROM pg_database WHERE datname='{database}';"):
            raise RecoveryError("target database already exists; cut-over never overwrites a database")
        pg.sql(service, roles_tool.create_roles_sql(roles, backup_bypassrls=backup_bypassrls), readonly=False)
        result["database_creation"] = "attempted_unconfirmed"
        pg.sql(service, f"CREATE DATABASE {identifier(database)} OWNER {identifier(roles.owner)} "
               "TEMPLATE template0 ENCODING 'UTF8';", readonly=False)
        result["database_creation"] = "created"
        restore_started = time.monotonic()
        pg.run("pg_restore", ["--no-password",
                              "--exit-on-error", "--single-transaction", "--no-owner",
                              "--no-privileges", "--role", roles.owner, "--dbname", service.connection(database),
                              str(dump)], service, readonly=False)
        result["restore_seconds"] = round(time.monotonic() - restore_started, 3)
        restored = flat_inventory.read_target(pg, service, database, expected)
        if recovery.cluster_identifier(pg, service) != target_id:
            raise RecoveryError("target cluster changed during restore")
        result["tables_verified"] = len(restored["table_counts"])
        result["rows_verified"] = sum(restored["table_counts"].values())
        result["critical_counts"] = {name: restored["table_counts"][name] for name in recovery.TABLES}
        result["heads"] = restored["heads"]
        pg.sql(service, "BEGIN;\n" + roles_tool.ownership_sql(roles, database, None)
               + roles_tool.grants_sql(roles, database) + "COMMIT;\n", database=database, readonly=False)
        verification = roles_tool.verify(pg, service, roles, database, backup_bypassrls=backup_bypassrls)
        result["roles"] = {"status": verification["status"], "checks": verification["checks"]}
        if verification["status"] != "passed":
            raise RecoveryError("least-privilege verification failed: " + ", ".join(
                name for name, ok in verification["checks"].items() if not ok))
        result["configure"] = {
            "DATABASE_URL": connection_template(service, database, roles.runtime),
            "MIGRATION_DATABASE_URL (operator-only file)": connection_template(service, database, roles.owner),
            "DATABASE_REQUIRE_RESTRICTED_ROLE": "true",
            "DATABASE_TLS_REQUIRED": "true",
            "backup service user": roles.backup,
        }
        result["status"] = "loaded_and_verified"
        return result
    except RecoveryError as exc:
        result["failure"] = str(exc)
        raise
    finally:
        result.update(completed_at=recovery.utcnow(), duration_seconds=round(time.monotonic() - started, 3),
                      database_retained=result["database_creation"] != "not_attempted")
        recovery.write_json_new(receipt_path, result)


def load(pg, service, dump, database, roles, expected_heads, receipt_path, *,
         backup_bypassrls, source_id, target_id, expected_sha256):
    receipt = _flat(dump)
    if receipt["sha256"] != expected_sha256:
        raise RecoveryError("backup differs from the independently approved checksum")
    # Use a private, immutable-for-this-operation copy for inventory and restore.
    with tempfile.TemporaryDirectory(prefix="db-move-") as directory:
        staged = Path(directory) / "database.dump"
        shutil.copyfile(dump, staged)
        if recovery.digest(staged) != expected_sha256:
            raise RecoveryError("backup changed during staging")
        return _load_staged(pg, service, staged, database, roles, expected_heads, receipt_path,
                            backup_bypassrls=backup_bypassrls, receipt=receipt,
                            source_id=source_id, target_id=target_id)


def parser() -> argparse.ArgumentParser:
    result = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    result.add_argument("--service-file", type=Path, default=os.environ.get("PGSERVICEFILE"))
    result.add_argument("--bin-dir", type=Path)
    result.add_argument("--allow-local-plaintext", action="store_true", help="synthetic loopback rehearsal only")
    commands = result.add_subparsers(dest="command", required=True)
    command = commands.add_parser("load", help="restore a verified flat dump into a new database on the target server")
    command.add_argument("--service", required=True, help="target administrator service (dbname=postgres)")
    command.add_argument("--dump", type=Path, required=True)
    command.add_argument("--expected-sha256", required=True)
    command.add_argument("--source-cluster-id", required=True)
    command.add_argument("--target-cluster-id", required=True)
    command.add_argument("--database", required=True)
    command.add_argument("--owner", default="talklee_owner")
    command.add_argument("--runtime", default="talklee_app")
    command.add_argument("--backup", default="talklee_backup")
    command.add_argument("--backup-bypassrls", action="store_true")
    command.add_argument("--expected-head", action="append", required=True)
    command.add_argument("--receipt", type=Path, required=True)
    return result


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.service_file is None:
            raise RecoveryError("--service-file or PGSERVICEFILE is required")
        service = recovery.Service(Path(args.service_file), args.service, args.allow_local_plaintext)
        payload = load(recovery.Postgres(args.bin_dir), service, args.dump, args.database,
                       roles_tool.Roles(args.owner, args.runtime, args.backup), args.expected_head,
                       args.receipt, backup_bypassrls=args.backup_bypassrls,
                       source_id=args.source_cluster_id, target_id=args.target_cluster_id,
                       expected_sha256=args.expected_sha256)
        print(json.dumps(payload, indent=2, sort_keys=True))
        return 0
    except (RecoveryError, OSError, ValueError) as exc:
        message = str(exc) if isinstance(exc, RecoveryError) else "local file/configuration operation failed; inspect protected inputs"
        print("CUTOVER FAILED: " + message, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
