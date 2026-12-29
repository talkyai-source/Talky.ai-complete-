"""List saved call limits that the call guard cannot apply. Changes nothing.

The guard refuses calls when a saved country, prefix, time zone or calling hour
is not valid. Run this before a release and correct each listed workspace.

Exit 0: every active limit can be applied. Exit 1: some cannot. Exit 2: not checked.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys

import asyncpg
import pytz

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.domain.services.phone_number_normalizer import validate_country, validate_dial_prefix

# Every workspace, on purpose: a read by the owner's own connection.
_ACTIVE = """SELECT DISTINCT ON (tenant_id) tenant_id, allowed_country_codes, blocked_country_codes, blocked_prefixes,
                    respect_business_hours, business_hours_start, business_hours_end, business_hours_timezone
               FROM public.tenant_call_limits WHERE is_active = TRUE ORDER BY tenant_id, effective_from DESC"""


def _valid(check, value) -> bool:
    try:
        check(value)
        return True
    except (TypeError, ValueError, pytz.UnknownTimeZoneError):
        return False


def problems(row) -> list[str]:
    """The settings of one saved row that the guard would refuse."""
    found = [name for name, check in (("allowed_country_codes", validate_country), ("blocked_country_codes", validate_country),
                                      ("blocked_prefixes", validate_dial_prefix))
             if not all(_valid(check, value) for value in row[name] or [])]
    if row["respect_business_hours"]:
        found += [name for name in ("business_hours_start", "business_hours_end") if row[name] is None]
        if not _valid(pytz.timezone, row["business_hours_timezone"] or ""):
            found.append("business_hours_timezone")
    return found


async def collect(conn) -> dict:
    async with conn.transaction(readonly=True):
        # PostgreSQL refuses a filtered answer instead of returning fewer rows.
        await conn.execute("SET LOCAL row_security=off")
        rows = await conn.fetch(_ACTIVE)
    listed = [{"tenant_id": str(row["tenant_id"]), "settings": found} for row in rows if (found := problems(row))]
    return {"checked": len(rows), "to_correct": listed}


async def main() -> int:
    conn = None
    try:
        conn = await asyncpg.connect(os.environ["MIGRATION_DATABASE_URL"], timeout=5, command_timeout=60)
        report = await collect(conn)
    except Exception as exc:
        print(json.dumps({"checked": None, "error_type": type(exc).__name__}))
        return 2
    finally:
        if conn is not None:
            await conn.close(timeout=5)
    print(json.dumps(report))
    return 1 if report["to_correct"] else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
