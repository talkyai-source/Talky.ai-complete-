"""Check private supplier costs, reconcile a statement, or record reviewed lines.

Only 'record' with the exact approved allocation hash can write. The reviewed
allocation also pins the exact supplier document. No remote provider is called.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import asyncpg

from app.domain.services.appsumo.licenses import DealError
from app.domain.services.appsumo.supplier_charges import prepare, process
from scripts.appsumo_offer import _read


async def _database(dsn, statement, action):
    db = await asyncpg.connect(dsn, timeout=10, command_timeout=30)
    try:
        async with db.transaction(isolation="repeatable_read", readonly=action != "record"):
            await db.execute("SET LOCAL lock_timeout='5s'")
            await db.execute("SET LOCAL search_path=pg_catalog,public,pg_temp")
            await db.execute("SET LOCAL app.bypass_rls='on'")
            await db.execute("SELECT set_config('app.current_user_id',$1,true)", str(statement.operator))
            return await process(db, statement, action)
    finally:
        await db.close(timeout=5)


def _run(args):
    body = _read(args.input, 8 * 1024 * 1024)
    source = _read(args.source, 32 * 1024 * 1024)
    statement = prepare(body, source)
    if args.action == "validate":
        return statement.summary()
    if args.action == "record" and args.approve != statement.allocation.hex():
        raise DealError("approval_mismatch")
    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        raise DealError("database_unconfigured")
    return asyncio.run(_database(dsn, statement, args.action))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    actions = parser.add_subparsers(dest="action", required=True)
    for command in ("validate", "match", "verify", "record"):
        sub = actions.add_parser(command, allow_abbrev=False)
        sub.add_argument("input", type=Path, help="Path to the private allocation JSON")
        sub.add_argument("--source", required=True, type=Path, help="Path to the matching supplier export")
        if command == "record":
            sub.add_argument("--approve", required=True, help="SHA-256 of the reviewed allocation file")
    try:
        result = _run(parser.parse_args(argv))
    except DealError as exc:
        print(json.dumps({"error": str(exc)}), file=sys.stderr)
        return 2
    except asyncpg.UniqueViolationError:
        print('{"error":"duplicate_supplier_reference"}', file=sys.stderr)
        return 2
    except Exception:
        print('{"error":"supplier_reconciliation_unconfirmed"}', file=sys.stderr)
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
