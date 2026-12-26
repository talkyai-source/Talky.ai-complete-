"""An operator can compare the full current partner set without changing benefits."""
import json
from dataclasses import replace
from uuid import uuid4

import pytest

from app.domain.services.appsumo.licenses import apply_change, claim, fingerprint, issue_ticket, read_grant
from app.domain.services.appsumo.operations import reconcile, snapshot_from
from tests.integration.test_appsumo_pg import _event, workspace_fixture as workspace_fixture


@pytest.mark.integration
@pytest.mark.asyncio
async def test_full_export_reconciliation_reports_differences_without_fixing_or_exposing_them(deal):
    db = deal.conn
    identifier, second = str(uuid4()), str(uuid4())
    activation = replace(_event("activate", 2), fingerprint=fingerprint(identifier))
    await apply_change(db, activation)
    await apply_change(db, replace(activation, fingerprint=fingerprint(second)))
    ticket = await issue_ticket(db, activation.fingerprint, "buyer", 1, issued_at=100)
    await claim(db, ticket, deal.a, deal.admin)

    def item(ref):
        return {"license_key": ref, "tier": 1, "partner_plan_name": "Sample 1", "status": "active", "refunded": False}

    async def compare(*items):
        _, snapshot = snapshot_from(json.dumps({"product_id": 82, "current": items}).encode())
        result = await reconcile(db, snapshot)
        assert all(value not in str(result) for value in (identifier, second, str(deal.a), "Sample 1"))
        return result

    ok = await compare(item(identifier), item(second))
    assert ok["matched"] == 2 and ok["ready"] is True and ok["unclaimed"] == 1
    bad = await compare({**item(identifier), "tier": 2}, item(str(uuid4())))
    assert bad["mismatched_rows"] == [1] and bad["unknown_rows"] == [2]
    assert bad["absent_from_snapshot"] == 1 and bad["ready"] is False
    assert (await read_grant(db, deal.a))["tier"] == 1
    await apply_change(db, replace(activation, kind="deactivate", event_ms=activation.event_ms + 1, refund=True))
    assert not (await compare(item(identifier), item(second)))["ready"]
    old = {**item(identifier), "status": "deactivated"}
    assert not (await compare(old, item(second)))["ready"]
    assert (await compare({**old, "refunded": True}, item(second)))["ready"]
