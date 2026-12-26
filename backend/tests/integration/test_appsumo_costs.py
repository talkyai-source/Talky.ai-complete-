"""Real row policies and a commit-time proof for private supplier allocations."""
from __future__ import annotations

import hashlib
import json
from dataclasses import replace
from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio

from app.domain.services.appsumo.licenses import DealError
from app.domain.services.appsumo.review import review_workspace
from app.domain.services.appsumo.supplier_charges import prepare, process
from tests.integration.test_appsumo_pg import _bind, outbound_campaigns, workspace_fixture as workspace_fixture

pytestmark = pytest.mark.integration


@pytest_asyncio.fixture
async def invoice(deal):
    await _bind(deal)
    db = deal.conn
    actor = uuid4()
    await db.execute(
        """INSERT INTO user_profiles(id,email,role,is_active,is_verified,email_verified_at)
           VALUES ($1,$2,'platform_admin',true,true,now())""", actor, f"{actor}@example.invalid")
    await db.execute("SELECT set_config('app.current_user_id',$1,true)", str(actor))
    now = await db.fetchval("SELECT now()")
    start = now - timedelta(days=3)
    end = now - timedelta(days=1)
    doc = {
        "supplier": "fictional", "account_reference": uuid4().hex, "invoice_reference": uuid4().hex,
        "operator_id": str(actor), "currency": "USD", "total_usd": "9.23", "unassigned_usd": "2.22",
        "period_start": start.isoformat(), "period_end": end.isoformat(), "lines": [],
    }
    campaigns = await outbound_campaigns(deal)
    for tenant, amount in [(deal.a, "0.012345678"), (deal.b, "6.89"), (deal.a, "0.107654322")]:
        at = start + timedelta(hours=4)
        call = await db.fetchval(
            """INSERT INTO calls (tenant_id,phone_number,status,started_at,ended_at,duration_seconds,campaign_id)
               VALUES ($1,'example','completed',$2,$3,21,$4) RETURNING id""",
            tenant, at, at + timedelta(seconds=21), campaigns[tenant])
        doc["lines"].append({"tenant_id": str(tenant), "call_id": str(call), "occurred_at": at.isoformat(),
                             "usage_reference": uuid4().hex, "component": "stt", "amount_usd": amount})
    return doc


def _item(doc):
    source = doc["invoice_reference"].encode()
    raw = json.dumps(dict(doc, source_sha256=hashlib.sha256(source).hexdigest())).encode()
    return prepare(raw, source)


async def _counts(db):
    return tuple(await db.fetchrow(
        """SELECT (SELECT count(*) FROM supplier_charge_statements),
                  (SELECT count(*) FROM tenant_supplier_charges),
                  (SELECT count(*) FROM billing_ledger)"""))


@pytest.mark.asyncio
async def test_only_verified_lines_are_counted_once_and_exclude_other_workspaces(deal, invoice):
    statement, db = _item(invoice), deal.conn
    before = await _counts(db)
    assert (await review_workspace(db, deal.a))["costs"]["assigned"] is None
    with pytest.raises(DealError, match="statement_missing"):
        await process(db, statement, "verify")
    preview = await process(db, statement, "match")
    assert not preview["recorded"] and not preview["written"] and await _counts(db) == before
    result = await process(db, statement, "record")
    assert result["written"] and result["recorded"] and result["lines"] == 3 and result["tenants"] == 2
    assert result["assigned_usd"] == "7.01" and result["unassigned_usd"] == "2.22"
    for action in ("record", "verify", "match"):
        repeated = await process(db, statement, action)
        assert repeated["recorded"] and not repeated["written"]
    assert await _counts(db) == (before[0] + 1, before[1] + 3, before[2])
    view = await review_workspace(db, deal.a)
    assert view["costs"]["assigned"] == {"lines": 2, "calls": 2, "statements": 1, "subtotal_usd": "0.120000000"}
    assert view["costs"]["coverage"] == "unavailable" and view["costs"]["known_subtotal_usd"] is None
    for private in (str(deal.b), invoice["invoice_reference"], invoice["operator_id"], statement.source.hex(),
                    invoice["lines"][0]["usage_reference"], invoice["lines"][0]["call_id"]):
        assert private not in str(view)
    # Retention of a call does not change a committed receipt.
    await db.execute("DELETE FROM calls WHERE tenant_id=$1 AND id=$2", deal.b, statement.rows[1][1])
    assert (await process(db, statement, "verify"))["recorded"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["other", "missing", "test", "time", "active", "future", "operator"])
async def test_invalid_link_in_last_row_aborts_the_entire_statement(deal, invoice, kind):
    db = deal.conn
    item = _item(invoice)
    call = item.rows[-1][1]
    if kind == "other":
        invoice["lines"][-1]["tenant_id"] = str(deal.b)
    if kind == "missing":
        invoice["lines"][-1]["call_id"] = str(uuid4())
    if kind == "test":
        await db.execute("UPDATE calls SET is_test=true WHERE id=$1", call)
    if kind == "time":
        invoice["lines"][-1]["occurred_at"] = invoice["period_start"]
    if kind == "active":
        await db.execute("UPDATE calls SET ended_at=NULL WHERE id=$1", call)
    if kind == "future":
        invoice["period_end"] = (item.end + timedelta(days=4)).isoformat()
    if kind == "operator":
        invoice["operator_id"] = str(deal.admin)
    before = await _counts(db)
    for action in ("match", "record"):
        with pytest.raises(DealError, match="supplier_call_unconfirmed|statement_period_open|verified_operator_required"):
            await process(db, _item(invoice), action)
    assert await _counts(db) == before


@pytest.mark.asyncio
async def test_cross_invoice_reuse_and_edited_mapping_are_rejected(deal, invoice):
    db = deal.conn
    await process(db, _item(invoice), "record")
    before = await _counts(db)
    invoice["lines"][0]["component"] = "llm"
    with pytest.raises(DealError, match="supplier_evidence_conflict"):
        await process(db, _item(invoice), "record")
    invoice["invoice_reference"] = uuid4().hex
    with pytest.raises(DealError, match="supplier_evidence_conflict"):
        await process(db, _item(invoice), "match")
    assert await _counts(db) == before


@pytest.mark.asyncio
async def test_database_enforces_balanced_atomic_receipts_even_for_direct_inserts(deal, invoice):
    item, db = _item(invoice), deal.conn
    before = await _counts(db)
    with pytest.raises(asyncpg.CheckViolationError, match="supplier_amount_or_period_mismatch"):
        await process(db, replace(item, unassigned=Decimal("0")), "record")
    assert await _counts(db) == before
    with pytest.raises(asyncpg.CheckViolationError, match="supplier_amount_or_period_mismatch"):
        async with db.transaction():
            await db.execute(
                "SELECT public.supplier_open_statement($1,$2,$3,$4,$5,$6,$7,$8,$9)",
                item.invoice, item.source, item.allocation, item.start, item.end, item.total,
                item.unassigned, len(item.rows), item.operator)
            await db.execute("SET CONSTRAINTS supplier_statement_balanced IMMEDIATE")
    assert await _counts(db) == before
    with pytest.raises(asyncpg.CheckViolationError, match="supplier_call_unconfirmed"):
        async with db.transaction():
            await db.execute(
                "SELECT public.supplier_open_statement($1,$2,$3,$4,$5,$6,$7,$8,$9)",
                item.invoice, item.source, item.allocation, item.start, item.end, item.total,
                item.unassigned, len(item.rows), item.operator)
            rows = list(item.rows)
            rows[-1] = (deal.b, *rows[-1][1:])
            await db.executemany(
                """INSERT INTO tenant_supplier_charges
                   (tenant_id,call_id,occurred_at,component,amount_usd,invoice_digest,line_digest,line_count,ordinal)
                   VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9)""", rows)
            await db.execute("SET CONSTRAINTS supplier_statement_balanced IMMEDIATE")
    assert await _counts(db) == before


@pytest.mark.asyncio
async def test_tenant_and_suspended_operator_cannot_read_or_insert_and_no_one_can_rewrite(deal, invoice):
    item, db = _item(invoice), deal.conn
    await process(db, item, "record")
    assert await db.execute(
        "UPDATE tenant_supplier_charges SET amount_usd=2 WHERE tenant_id=$1", deal.a) == "UPDATE 0"
    assert await db.execute(
        "DELETE FROM supplier_charge_statements WHERE invoice_digest=$1", item.invoice) == "DELETE 0"
    await db.execute("SELECT set_config('app.current_tenant_id',$1,true)", str(deal.a))
    await db.execute("SET LOCAL app.bypass_rls='off'")
    assert (await _counts(db))[:2] == (0, 0)
    with pytest.raises(DealError, match="verified_operator_required"):
        await process(db, item, "verify")
    with pytest.raises(asyncpg.InsufficientPrivilegeError):
        async with db.transaction():
            await db.fetchval("SELECT public.supplier_statement_status($1,$2,$3,$4::bytea[])",
                              item.invoice, item.source, item.allocation, [])
    await db.execute("SET LOCAL app.bypass_rls='on'")
    await db.execute("SELECT set_config('app.current_user_id',$1,true)", str(deal.admin))
    assert (await _counts(db))[:2] == (0, 0)
    await db.execute("SELECT set_config('app.current_user_id',$1,true)", str(item.operator))
    await db.execute("UPDATE user_profiles SET is_active=false WHERE id=$1", item.operator)
    assert (await _counts(db))[:2] == (0, 0)
    with pytest.raises(DealError, match="verified_operator_required"):
        await process(db, item, "record")
