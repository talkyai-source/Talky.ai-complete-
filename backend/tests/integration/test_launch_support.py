"""Exercise the two service deadlines and staff escalation without a real mailbox."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest

from app.domain.services.support import jobs, notifications
from app.domain.services.support.config import load_settings
from tests.helpers.support_db import new_request_id, support_db

pytestmark = pytest.mark.integration
postgres = support_db
STAFF = "support@example.invalid"


@pytest.mark.parametrize("action,expected", [
    ("internal", {"first_response", "resolution"}),
    ("reply", {"resolution"}),
    ("resolved", set()),
])
async def test_staff_actions_and_deadline_receipts(postgres, monkeypatch, action, expected):
    db = postgres
    service = SimpleNamespace(
        send_email=AsyncMock(return_value={"status": "sent"}),
        send_slack_notification=AsyncMock(return_value={"status": "failed"}),
    )
    monkeypatch.setattr(notifications, "get_notification_service", lambda: service)
    monkeypatch.setenv("SUPPORT_STAFF_ALERT_EMAIL", STAFF)
    for priority in ("URGENT", "HIGH", "NORMAL", "LOW"):
        for clock in ("FIRST_RESPONSE", "RESOLUTION"):
            monkeypatch.delenv(f"SUPPORT_SLA_{priority}_{clock}_MINUTES", raising=False)
    settings = load_settings()
    assert set(settings.sla) == {"urgent", "high", "normal", "low"}
    for first, resolution in settings.sla.values():
        assert timedelta() < first < timedelta(days=4)
        assert first < resolution < timedelta(days=14)

    response = await db.http("a_user", "POST", "/support/tickets", json={
        "request_id": new_request_id(), "subject": "Workspace activation",
        "category": "billing", "description": "Please help me locate the purchased minutes.",
    })
    assert response.status_code == 201
    ticket = response.json()
    key = UUID(ticket["id"])
    route = f"/support/tickets/{key}"
    reply = await db.http("staff", "POST", f"/admin{route}/messages", json={
        "request_id": new_request_id(), "body": "I have checked the workspace.",
        "internal": action == "internal",
    })
    assert reply.status_code in (200, 201)
    if action == "resolved":
        done = await db.http("a_user", "POST", route + "/resolve", json={"request_id": new_request_id()})
        assert done.json()["status"] == "resolved"
    due = await db.owner.fetchrow(
        """SELECT created_at, first_response_due_at, resolution_due_at FROM support_tickets
           WHERE id=$1 AND tenant_id=$2""", key, db.tenants["a"])
    first, resolution = settings.sla[ticket["priority"]]
    assert due["created_at"] + first == due["first_response_due_at"]
    assert due["created_at"] + resolution == due["resolution_due_at"]
    service.send_email.reset_mock()
    service.send_slack_notification.reset_mock()
    # Include two passes at each boundary. Every deadline fires at most once.
    for deadline in (due["first_response_due_at"], due["resolution_due_at"]):
        for _ in range(2):
            await jobs.mark_missed_deadlines(db.pool, settings, now=deadline)
    events = await db.owner.fetch(
        """SELECT type, from_value, to_value FROM support_ticket_events
           WHERE ticket_id=$1 AND tenant_id=$2""", key, db.tenants["a"])
    breaches = [row["to_value"] for row in events if row["type"] == "sla_breached"]
    assert sorted(breaches) == sorted(expected)
    receipts = [(row["from_value"], row["to_value"]) for row in events
                if row["type"] == "notification" and ":sla_" in row["from_value"]]
    assert sorted(receipts) == sorted(
        (f"{channel}:sla_{deadline}", outcome)
        for deadline in expected for channel, outcome in (("slack", "failed"), ("email", "sent"))
    )
    assert [call.args[0] for call in service.send_email.await_args_list] == [STAFF] * len(expected)
    assert service.send_slack_notification.await_count == len(expected)
    queue = await db.http("staff", "GET", "/admin/support/tickets?sla=breached")
    assert (ticket["id"] in {item["id"] for item in queue.json()["items"]}) == bool(expected)
