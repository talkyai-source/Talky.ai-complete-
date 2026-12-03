"""Production dispatcher and ledger with synthetic provider reads on migrated PostgreSQL."""

import pytest

from app.core.db_utils import acquire_with_tenant
from app.domain.services.billing_webhooks import BillingWebhookReviewRequired
from app.domain.services.payment_reviews import list_payment_reviews
from tests.integration.test_billing_topup_events import event, process, topup_db  # noqa: F401
from tests.integration.test_billing_webhook_migration import webhook_db  # noqa: F401

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("kind,status", [("charge.dispute.updated", "needs_response"),
                                         ("charge.dispute.funds_withdrawn", "under_review"),
                                         ("charge.dispute.closed", "lost")])
async def test_escalated_inquiry_debits_once_and_win_restores_once(topup_db, kind, status):
    f = topup_db
    await process(f, event(f, "paid"))
    f.data.charge["disputed"] = True
    f.data.dispute["status"] = "warning_needs_response"
    with pytest.raises(BillingWebhookReviewRequired):
        await process(f, event(f, "inquiry", "charge.dispute.created"))
    async with acquire_with_tenant(f.db.admin, None) as conn:
        rows = await list_payment_reviews(conn)
        review = next(row for row in rows["items"] if row["event_id"] == event(f, "inquiry")["id"])
        assert review["tenant_id"] == str(f.db.tenant) and review["kind"] == "minutes"
    f.data.dispute["status"] = status
    await process(f, event(f, "escalation", kind))
    await process(f, event(f, "duplicate", kind))
    if status != "lost":
        f.data.dispute["status"] = "won"
        await process(f, event(f, "close", "charge.dispute.closed"))
        await process(f, event(f, "another_close", "charge.dispute.closed"))
    async with acquire_with_tenant(f.db.admin, None) as conn:
        rows = await conn.fetch(
            "SELECT kind,minutes_delta FROM billing_ledger WHERE order_id=$1 ORDER BY id", f.data.store["order"]["id"])
    effects = [(r["kind"], r["minutes_delta"]) for r in rows]
    assert effects == ([("topup", 250), ("dispute", -250)] + ([("adjustment", 250)] if status != "lost" else []))
