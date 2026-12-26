"""Reconcile a private supplier statement with completed call records.

An operator attests the mapping from a line-level export to a call. Never
allocate a percentage of account-wide charges or edit the customer ledger.
"""
from __future__ import annotations

import hashlib
import json
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field

from app.domain.services.call_status import TERMINAL_CALL_STATUSES

from .economics import Amount, Digest
from .licenses import DealError
from .webhook import json_object


def _stamp(value):
    if not isinstance(value, str) or not re.fullmatch(
            r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}([.]\d{1,6})?(Z|[+-]\d{2}:\d{2})", value):
        raise ValueError("Invalid timestamp")
    return datetime.fromisoformat(value)


def _id(value):
    if not isinstance(value, str) or not (parsed := UUID(value)).int or str(parsed) != value:
        raise ValueError("Invalid reference")
    return parsed


Time = Annotated[AwareDatetime, BeforeValidator(_stamp)]
Reference = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,159}$")]
Identifier = Annotated[UUID, BeforeValidator(_id)]


class _Line(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    usage_reference: Reference
    tenant_id: Identifier
    call_id: Identifier
    component: Literal["stt", "llm", "tts", "realtime", "carrier"]
    occurred_at: Time
    amount_usd: Amount


class _Allocation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)
    supplier: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    account_reference: Reference
    invoice_reference: Reference
    source_sha256: Digest
    operator_id: Identifier
    currency: Literal["USD"]
    period_start: Time
    period_end: Time
    total_usd: Amount
    unassigned_usd: Amount
    lines: list[_Line] = Field(min_length=1, max_length=10_000)


@dataclass(frozen=True, slots=True)
class Statement:
    invoice: bytes
    source: bytes
    allocation: bytes
    operator: UUID
    start: datetime
    end: datetime
    total: Decimal
    unassigned: Decimal
    rows: tuple[tuple, ...]

    def summary(self) -> dict:
        return {"allocation_sha256": self.allocation.hex(), "lines": len(self.rows),
                "tenants": len({r[0] for r in self.rows}), "assigned_usd": format(self.total - self.unassigned, "f"),
                "unassigned_usd": format(self.unassigned, "f"), "written": False}


def _ref(data, kind, value):
    row = json.dumps([kind, data.supplier, data.account_reference, value], separators=(",", ":"))
    return hashlib.sha256(row.encode("ascii")).digest()


def prepare(raw: bytes, source: bytes) -> Statement:
    try:
        data = _Allocation.model_validate(json_object(raw))
        if not source or hashlib.sha256(source).hexdigest() != data.source_sha256:
            raise DealError("supplier_source_mismatch")
        if data.period_start >= data.period_end or len({r.usage_reference for r in data.lines}) != len(data.lines):
            raise DealError("invalid_period_or_duplicate_line")
        if any(r.amount_usd <= 0 or not data.period_start <= r.occurred_at < data.period_end for r in data.lines):
            raise DealError("invalid_charge_or_time")
        with localcontext() as ctx:
            ctx.prec = 48
            if sum((r.amount_usd for r in data.lines), data.unassigned_usd) != data.total_usd:
                raise DealError("statement_does_not_balance")
        invoice = _ref(data, "invoice", data.invoice_reference)
        rows = tuple((r.tenant_id, r.call_id, r.occurred_at, r.component, r.amount_usd, invoice,
                      _ref(data, "usage", r.usage_reference), len(data.lines), i)
                     for i, r in enumerate(data.lines, 1))
        return Statement(invoice, bytes.fromhex(data.source_sha256), hashlib.sha256(raw).digest(),
                         data.operator_id, data.period_start, data.period_end, data.total_usd,
                         data.unassigned_usd, rows)
    except DealError:
        raise
    except (TypeError, ValueError, OverflowError, ArithmeticError, RecursionError):
        raise DealError("invalid_supplier_allocation") from None


async def _match(conn, statement: Statement, *, existing: bool):
    tenants = defaultdict(list)
    for row in statement.rows:
        tenants[row[0]].append(row)
    for tenant_id, rows in tenants.items():
        if existing:
            saved = await conn.fetch(
                """SELECT tenant_id,call_id,occurred_at,component,amount_usd,invoice_digest,
                          line_digest,line_count,ordinal FROM tenant_supplier_charges
                    WHERE tenant_id=$1 AND invoice_digest=$2 ORDER BY ordinal""", tenant_id, statement.invoice)
            if [tuple(r) for r in saved] != rows:
                raise DealError("supplier_lines_unconfirmed")
            continue
        calls = await conn.fetch(
            """SELECT id,started_at,ended_at FROM calls
                WHERE tenant_id=$1 AND id=ANY($2::uuid[]) AND is_test IS FALSE
                  AND started_at IS NOT NULL AND ended_at<=now() AND status=ANY($3::text[])""",
            tenant_id, list({r[1] for r in rows}), list(TERMINAL_CALL_STATUSES))
        bounds = {r["id"]: (r["started_at"], r["ended_at"]) for r in calls}
        if any(r[1] not in bounds or not bounds[r[1]][0] <= r[2] <= bounds[r[1]][1] for r in rows):
            raise DealError("supplier_call_unconfirmed")


async def process(conn, statement: Statement, action: str) -> dict:
    if not conn.is_in_transaction() or action not in {"match", "verify", "record"}:
        raise DealError("invalid_allocation_operation")
    if not await conn.fetchval(
        """SELECT public.supplier_allocation_operator()
                  AND NULLIF(current_setting('app.current_user_id',TRUE),'')::uuid=$1""", statement.operator):
        raise DealError("verified_operator_required")
    if not await conn.fetchval("SELECT $1::timestamptz<=now()", statement.end):
        raise DealError("statement_period_open")
    state = await conn.fetchval(
        "SELECT public.supplier_statement_status($1,$2,$3,$4::bytea[])",
        statement.invoice, statement.source, statement.allocation, [r[6] for r in statement.rows])
    if state not in {"new", "recorded"}:
        raise DealError("supplier_evidence_conflict")
    recorded = state == "recorded"
    if not recorded and action == "verify":
        raise DealError("statement_missing")
    await _match(conn, statement, existing=recorded)
    result = {**statement.summary(), "recorded": recorded}
    if recorded or action != "record":
        return result
    async with conn.transaction():
        await conn.execute(
            "SELECT public.supplier_open_statement($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            statement.invoice, statement.source, statement.allocation, statement.start, statement.end,
            statement.total, statement.unassigned, len(statement.rows), statement.operator)
        await conn.executemany(
            """INSERT INTO tenant_supplier_charges
                   (tenant_id,call_id,occurred_at,component,amount_usd,invoice_digest,line_digest,line_count,ordinal)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""", statement.rows)
        await conn.execute("SET CONSTRAINTS supplier_statement_balanced IMMEDIATE")
        await conn.execute("SET CONSTRAINTS supplier_statement_balanced DEFERRED")
    return {**result, "recorded": True, "written": True}
