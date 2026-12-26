"""Check a private offer, publish approved terms or compare a private snapshot.

Run from the backend folder with python -m scripts.appsumo_offer. Provide
only an input path and, for publish, the approved SHA-256 of that exact file.
No settings files are loaded. Connection details are read from the environment.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import asyncpg

from app.domain.services.appsumo.licenses import DealError, publish
from app.domain.services.appsumo.operations import catalog_from, reconcile, snapshot_from


def _read(path, limit):
    if path.is_symlink() or not path.is_file():
        raise DealError("private_file_required")
    with path.open("rb") as stream:
        raw = stream.read(limit + 1)
    if not 0 < len(raw) <= limit:
        raise DealError("invalid_file_size")
    return raw


async def _database(dsn, action, payload):
    db = await asyncpg.connect(dsn, timeout=10, command_timeout=30)
    try:
        async with db.transaction(isolation="repeatable_read", readonly=action == "reconcile"):
            await db.execute("SET LOCAL lock_timeout='5s'")
            await db.execute("SET LOCAL search_path=pg_catalog,public")
            await db.execute("SET LOCAL app.bypass_rls='on'")
            if action == "reconcile":
                return await reconcile(db, payload)
            if action != "publish":
                raise DealError("unsupported_operation")
            await publish(db, payload.versions)
            return {"versions": len(payload.versions), "written": True}
    finally:
        await db.close(timeout=5)


def _run(args):
    audit = args.action == "reconcile"
    raw = _read(args.input, 32 * 1024 * 1024 if audit else 512 * 1024)
    product, payload = (snapshot_from if audit else catalog_from)(raw)
    digest = hashlib.sha256(raw).hexdigest()
    if args.action == "validate":
        return {"versions": len(payload.versions), "written": False, "sha256": digest}
    if os.getenv("APPSUMO_PRODUCT_ID") != str(product):
        raise DealError("wrong_product")
    if args.action == "publish" and args.approve != digest:
        raise DealError("approval_mismatch")
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise DealError("database_unconfigured")
    return asyncio.run(_database(dsn, args.action, payload))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for command in ("validate", "publish", "reconcile"):
        sub = actions.add_parser(command, allow_abbrev=False)
        sub.add_argument("input", type=Path, help="Path to a private JSON document outside the repository")
        if command == "publish":
            sub.add_argument("--approve", required=True, help="SHA-256 of the reviewed file")
    args = parser.parse_args(argv)
    try:
        result = _run(args)
    except DealError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except Exception:
        # Database and parser diagnostics can include buyer data or credentials.
        print('{"error":"operator_check_unconfirmed"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0 if result.get("ready", True) else 1


if __name__ == "__main__":
    raise SystemExit(main())
