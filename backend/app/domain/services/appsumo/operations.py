"""Private, offline offer validation and read-only partner comparison.

Inputs are normalized by the operator, never accepted from a request. Only row
numbers and counts leave reconciliation. A comparison cannot grant a license.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .catalog import DealCatalog, DealTier, PositiveCount
from .licenses import DealError
from .webhook import json_object, key_digest


class _VersionFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    product_id: PositiveCount
    versions: list[DealTier] = Field(min_length=1, max_length=500)


def catalog_from(raw: bytes) -> tuple[int, DealCatalog]:
    try:
        doc = json_object(raw)
        if not all(isinstance(entry.get("effective_from"), str) for entry in doc["versions"]):
            raise ValueError
        parsed = _VersionFile.model_validate_json(json.dumps(doc))
        return parsed.product_id, DealCatalog(parsed.versions)
    except (AttributeError, KeyError, TypeError, ValueError, OverflowError, RecursionError):
        raise DealError("invalid_catalog") from None


class _PartnerRow(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    reference: str = Field(alias="license_key", min_length=36, max_length=36)
    tier: PositiveCount
    partner_plan_name: str = Field(min_length=1, max_length=150)
    status: Literal["active", "inactive", "deactivated"]
    refunded: bool


class _SnapshotFile(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    product_id: PositiveCount
    current: list[_PartnerRow] = Field(min_length=1, max_length=100_000)


@dataclass(frozen=True, slots=True)
class PartnerRecord:
    tier: int
    plan: str
    status: str
    refunded: bool


def snapshot_from(raw: bytes) -> tuple[int, dict[bytes, PartnerRecord]]:
    try:
        parsed = _SnapshotFile.model_validate(json_object(raw))
        rows = {}
        for item in parsed.current:
            ref = key_digest(item.reference)
            name = item.partner_plan_name
            if (ref in rows or name != name.strip() or not name.isprintable()
                    or (item.refunded and item.status != "deactivated")):
                raise ValueError
            rows[ref] = PartnerRecord(item.tier, name, item.status, item.refunded)
        return parsed.product_id, rows
    except (TypeError, ValueError, OverflowError, RecursionError):
        raise DealError("invalid_snapshot") from None


async def reconcile(conn, current: dict[bytes, PartnerRecord]) -> dict:
    """Compare the complete set of current references for this installation's one listing."""
    if not current or not conn.is_in_transaction():
        raise DealError("missing_snapshot_or_transaction")
    unknown, differing = [], []
    matched = waiting = 0
    numbered = list(enumerate(current.items(), 1))
    for start in range(0, len(numbered), 500):
        group = numbered[start:start + 500]
        rows = await conn.fetch(
            "SELECT * FROM public.appsumo_compare($1::bytea[])", [ref for _, (ref, _) in group])
        local = {row["fingerprint"]: row for row in rows}
        for number, (ref, item) in group:
            row = local.get(ref)
            if not row:
                unknown.append(number)
                continue
            actual = PartnerRecord(row["tier"], row["partner_plan_name"], row["state"], row["refunded"])
            if actual != item or not row["projected"]:
                differing.append(number)
                continue
            matched += 1
            if item.status == "active" and not row["bound"]:
                waiting += 1
    total = await conn.fetchval("SELECT public.appsumo_license_count()")
    missing = total - len(current) + len(unknown)
    return {
        "ready": not (unknown or differing or missing),
        "matched": matched, "unclaimed": waiting,
        "unknown_rows": unknown, "mismatched_rows": differing, "absent_from_snapshot": missing,
    }
