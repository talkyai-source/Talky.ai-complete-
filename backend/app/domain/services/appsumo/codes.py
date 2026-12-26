"""Private alternate redemption by possession of a one-time, high-entropy code.

An imported reference is not an entitlement. A buyer still needs a verified
account, a recent session, a workspace preview and the normal atomic claim.
"""
from __future__ import annotations

import base64
import re
import secrets
import time
from dataclasses import dataclass
from datetime import UTC, datetime

from .licenses import Change, DealError, apply_change, fingerprint, issue_ticket

HEADER = "product_id,version,code"
MAX_BATCH = 5000
MAX_BYTES = 512 * 1024
_CODE = re.compile(r"TL[A-Z2-7]{32}")
_VERSION = re.compile(r"[a-z0-9][a-z0-9_-]{0,31}")


@dataclass(frozen=True, slots=True)
class Batch:
    product: int
    version: str
    references: tuple[bytes, ...]


def reference(product: int, code: str) -> bytes:
    if type(product) is not int or not 0 < product < 2**31 or not isinstance(code, str) or not _CODE.fullmatch(code):
        raise DealError("invalid_code")
    return fingerprint(f"code:v1:{product}:{code}")


def generate(product: int, version: str, count: int) -> bytes:
    if (type(count) is not int or not 0 < count <= MAX_BATCH or type(product) is not int
            or not 0 < product < 2**31 or not isinstance(version, str) or not _VERSION.fullmatch(version)):
        raise DealError("invalid_batch")
    values = set()
    for _ in range(count):
        values.add("TL" + base64.b32encode(secrets.token_bytes(20)).decode("ascii"))
    if len(values) != count:
        raise DealError("duplicate_code")
    return (HEADER + "\n" + "".join(f"{product},{version},{code}\n" for code in sorted(values))).encode("ascii")


def parse_csv(raw: bytes) -> Batch:
    """Accept only the three canonical unquoted columns. Forget raw codes after parsing."""
    if not isinstance(raw, bytes) or not 0 < len(raw) <= MAX_BYTES or not raw.isascii():
        raise DealError("invalid_batch")
    rows = raw.replace(b"\r\n", b"\n").decode("ascii").removesuffix("\n").split("\n")
    if rows[0] != HEADER or not 1 <= len(rows) - 1 <= MAX_BATCH:
        raise DealError("invalid_batch")
    identity = None
    refs = set()
    for line in rows[1:]:
        fields = line.split(",")
        if len(fields) != 3 or not re.fullmatch(r"[1-9][0-9]{0,9}", fields[0]) or not _VERSION.fullmatch(fields[1]):
            raise DealError("invalid_batch")
        if identity is None:
            identity = fields[:2]
        if fields[:2] != identity:
            raise DealError("invalid_batch")
        ref = reference(int(fields[0]), fields[2])
        if ref in refs:
            raise DealError("duplicate_code")
        refs.add(ref)
    return Batch(int(identity[0]), identity[1], tuple(sorted(refs)))


async def _process(conn, batch: Batch, *, revoke: bool) -> int:
    if not conn.is_in_transaction():
        raise RuntimeError("A scoped transaction is required")
    async with conn.transaction():
        terms = await conn.fetchrow(
            "SELECT partner_plan_name,tier,effective_from FROM public.appsumo_read_terms($1)", batch.version)
        now = datetime.now(UTC)
        if not terms or terms["effective_from"] > now:
            raise DealError("unavailable_tier")
        changed = 0
        for ref in batch.references:
            # Take the provider writer lock before the row lock. Batches are sorted.
            await conn.execute("SELECT pg_advisory_xact_lock($1::bigint)", int.from_bytes(ref[:8], "big", signed=True))
            current = await conn.fetchrow("SELECT * FROM public.appsumo_lock_reference($1)", ref)
            if revoke:
                if not current or current["retired_at"] or current["version"] != batch.version:
                    raise DealError("unknown_code")
                if current["state"] == "deactivated":
                    continue
            elif current:
                raise DealError("duplicate_code")
            event = Change("deactivate" if revoke else "activate", ref, time.time_ns() // 1_000_000, now,
                           terms["tier"], terms["partner_plan_name"], refund=revoke)
            if await apply_change(conn, event) != "applied":
                raise DealError("batch_conflict")
            # A newer catalog version must not silently replace the reviewed grant.
            installed = await conn.fetchrow("SELECT * FROM public.appsumo_lock_reference($1)", ref)
            if not installed or installed["version"] != batch.version:
                raise DealError("tier_changed")
            changed += 1
        return changed


async def load_batch(conn, batch: Batch) -> int:
    return await _process(conn, batch, revoke=False)


async def revoke_batch(conn, batch: Batch) -> int:
    return await _process(conn, batch, revoke=True)


def ticket_scope(product, tenant, user, session) -> str:
    return f"code:v1:{product}:{tenant}:{user}:{session}:"


async def review_code(conn, product, code, tenant, user, session) -> str:
    ref = reference(product, code)
    row = await conn.fetchrow("SELECT * FROM public.appsumo_lock_reference($1)", ref)
    if not row or row["tenant_id"] or row["retired_at"] or row["state"] != "active":
        raise DealError("invalid_code")
    tier = await conn.fetchval("SELECT tier FROM public.appsumo_read_terms($1)", row["version"])
    return await issue_ticket(conn, ref, f"code-owner:{user}", tier, issued_at=int(time.time()),
                              scope=ticket_scope(product, tenant, user, session))
