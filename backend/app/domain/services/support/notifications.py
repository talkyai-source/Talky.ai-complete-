"""Support emails and staff alerts, sent after the ticket transaction commits.

A failed send never undoes the ticket. Every attempt's outcome is recorded as
a ``notification`` ticket event (``email:ticket_created`` -> ``sent``/
``skipped``/``failed``). Customer emails never contain internal notes or the
body of a staff reply; they link back to the ticket.
"""
from __future__ import annotations

import logging
from typing import Any
from uuid import UUID

from app.core.db_utils import acquire_with_tenant
from app.domain.services.email_template_manager import EmailTemplate, get_email_template_manager
from app.domain.services.notification_service import get_notification_service
from app.domain.services.support import ticket_store
from app.domain.services.support.config import SupportSettings
from app.domain.services.support.vocabulary import ticket_display_number

logger = logging.getLogger(__name__)

STAFF_ALERT_EMAILS_PER_TENANT_PER_HOUR = 10
STAFF_ALERT_SLACK_POSTS_PER_TENANT_PER_HOUR = 30
_STAFF_ALERT_KINDS = ("staff_new_ticket", "staff_customer_reply", "sla_first_response", "sla_resolution")
_STAFF_ALERT_KINDS_WITHOUT_REPLIES = tuple(k for k in _STAFF_ALERT_KINDS if k != "staff_customer_reply")
REPLY_ALERT_QUIET_MINUTES = 15

_TEMPLATES = (
    EmailTemplate(
        name="support_ticket_created", variables=["number", "subject", "link"],
        description="Customer: a support ticket was opened.",
        subject_template="[{{ number }}] We received your support request",
        body_template=("Hi {{ name | default('there', true) }},\n\nWe received your request \"{{ subject }}\" "
                       "as ticket {{ number }}. Our support team will reply here:\n{{ link }}\n\n"
                       "You can add details or files to the ticket at any time.\n\n{{ brand_name }} Support"),
        body_html_template=("<p>Hi {{ name | default('there', true) }},</p><p>We received your request "
                            "&ldquo;{{ subject }}&rdquo; as ticket <strong>{{ number }}</strong>.</p>"
                            "<p><a href=\"{{ link }}\">Open your ticket</a> to follow it or add details.</p>"
                            "<p>{{ brand_name }} Support</p>")),
    EmailTemplate(
        name="support_staff_reply", variables=["number", "subject", "link"],
        description="Customer: support replied (the reply itself stays in the app).",
        subject_template="[{{ number }}] Support replied to your request",
        body_template=("Hi {{ name | default('there', true) }},\n\nOur support team replied to ticket {{ number }} "
                       "(\"{{ subject }}\"). Read the reply and respond here:\n{{ link }}\n\n{{ brand_name }} Support"),
        body_html_template=("<p>Hi {{ name | default('there', true) }},</p><p>Our support team replied to ticket "
                            "<strong>{{ number }}</strong> (&ldquo;{{ subject }}&rdquo;).</p>"
                            "<p><a href=\"{{ link }}\">Read the reply</a></p><p>{{ brand_name }} Support</p>")),
    EmailTemplate(
        name="support_ticket_resolved", variables=["number", "subject", "link"],
        description="Customer: ticket resolved, with a rating link.",
        subject_template="[{{ number }}] Your support request was resolved",
        body_template=("Hi {{ name | default('there', true) }},\n\nTicket {{ number }} (\"{{ subject }}\") was marked "
                       "resolved. If something is still wrong, reply within 7 days to reopen it.\n\n"
                       "How did we do? Rate the help you received:\n{{ link }}\n\n{{ brand_name }} Support"),
        body_html_template=("<p>Hi {{ name | default('there', true) }},</p><p>Ticket <strong>{{ number }}</strong> "
                            "(&ldquo;{{ subject }}&rdquo;) was marked resolved. If something is still wrong, "
                            "reply within 7 days to reopen it.</p><p><a href=\"{{ link }}\">Rate the help you "
                            "received</a></p><p>{{ brand_name }} Support</p>")),
    EmailTemplate(
        name="support_staff_alert", variables=["number", "priority", "category", "headline", "link"],
        description="Staff: a new ticket, a customer reply or a missed deadline.",
        subject_template="[{{ priority | upper }}] {{ headline }}: {{ number }}",
        body_template=("{{ headline }}: {{ number }}\nPriority: {{ priority }}\nCategory: {{ category }}\n"
                       "Tenant: {{ tenant }}\nSubject: {{ subject }}\n\n"
                       "{% if link %}{{ link }}{% else %}Open it in the staff console: Admin app, Support.{% endif %}"
                       "\n\n{{ brand_name }} Support"),
        body_html_template=("<p><strong>{{ headline }}: {{ number }}</strong></p><p>Priority: {{ priority }}<br>"
                            "Category: {{ category }}<br>Tenant: {{ tenant }}<br>Subject: {{ subject }}</p>"
                            "{% if link %}<p><a href=\"{{ link }}\">Open in the staff console</a></p>"
                            "{% else %}<p>Open it in the staff console: Admin app, Support.</p>{% endif %}<p>{{ brand_name }} Support</p>")),
    EmailTemplate(
        name="support_staff_alert_minimal", variables=["number", "priority", "headline", "link"],
        description="Staff: a new ticket, a customer reply or a missed deadline, sent to the operations address: no customer text.",
        subject_template="[{{ priority | upper }}] {{ headline }}: {{ number }}",
        body_template=("{{ headline }}: {{ number }}\nPriority: {{ priority }}\n\n"
                       "{% if link %}{{ link }}{% else %}Open it in the staff console: Admin app, Support.{% endif %}"
                       "\n\n"
                       "No staff alert address is set for the help centre, so this short note went to the "
                       "operations alert address. It leaves out the customer's words on purpose.\n\n"
                       "{{ brand_name }} Support"),
        body_html_template=("<p><strong>{{ headline }}: {{ number }}</strong></p><p>Priority: {{ priority }}</p>"
                            "{% if link %}<p><a href=\"{{ link }}\">Open in the staff console</a></p>"
                            "{% else %}<p>Open it in the staff console: Admin app, Support.</p>{% endif %}"
                            "<p>No staff alert address is set for the help centre, so this short note went to the "
                            "operations alert address. It leaves out the customer's words on purpose.</p>"
                            "<p>{{ brand_name }} Support</p>")),
)


def _register_templates() -> Any:
    manager = get_email_template_manager()
    for template in _TEMPLATES:
        if manager.get_template(template.name) is None:
            manager.add_template(template)
    return manager


def _outcome(result: dict | None) -> str:
    status = (result or {}).get("status")
    return "sent" if status in {"success", "sent"} else "skipped" if status == "skipped" else "failed"


async def _contact(pool, ticket_id: UUID, tenant_id: str) -> dict | None:
    async with acquire_with_tenant(pool, None) as conn:
        row = await conn.fetchrow(
            """SELECT t.id, t.number, t.subject, t.priority, t.category, rq.email, rq.name,
                      tn.business_name AS tenant
               FROM support_tickets t JOIN tenants tn ON tn.id = t.tenant_id
               LEFT JOIN user_profiles rq ON rq.id = t.requester_user_id
               WHERE t.id = $1 AND t.tenant_id = $2""", ticket_id, tenant_id)
    return dict(row) if row else None


async def _record(pool, ticket_id: UUID, tenant_id: str, kind: str, outcome: str) -> None:
    try:
        async with acquire_with_tenant(pool, None) as conn:
            await ticket_store.insert_event(conn, ticket_id=ticket_id, tenant_id=tenant_id, actor_id=None,
                                            type="notification", from_value=kind, to_value=outcome)
    except Exception as exc:  # the send already happened; recording must not raise into the caller
        logger.warning("support_notification_record_failed kind=%s error_type=%s", kind, type(exc).__name__)


async def _email_customer(pool, ticket_id: UUID, tenant_id: str, template: str, settings: SupportSettings) -> str:
    contact = await _contact(pool, ticket_id, tenant_id)
    if contact is None:
        return "skipped"
    if not contact.get("email"):
        outcome = "skipped"
    else:
        rendered = _register_templates().render_email(
            template, name=contact.get("name"), number=ticket_display_number(contact["number"]),
            subject=contact["subject"], link=settings.ticket_url(ticket_id))
        try:
            outcome = _outcome(await get_notification_service().send_email(
                contact["email"], rendered.subject, rendered.body_html or rendered.body, text_body=rendered.body))
        except Exception as exc:
            logger.warning("support_email_failed template=%s error_type=%s", template, type(exc).__name__)
            outcome = "failed"
    await _record(pool, ticket_id, tenant_id, f"email:{template.removeprefix('support_')}", outcome)
    return outcome


async def _staff_alert_budget_left(pool, tenant_id: str, kind: str = "staff_new_ticket",
                                   channel: str = "email") -> bool:
    """False once this account has caused the hourly limit of staff alert attempts on a channel.

    The emails leave through the platform's own mailbox, the one that also sends
    sign-up codes and outage alerts; one account must not be able to flood it.
    Counted from the ticket events this module records: an email that was sent and
    one that failed both count, because each opens a connection to the mailbox. If
    the count cannot be read, no email is sent. A customer-reply alert counts every staff
    alert kind, so replies give way when the account is busy; every other kind counts
    only the kinds that are not replies, so replies cannot silence a new-ticket or
    missed-deadline alert. The same count runs for Slack posts (channel "slack", limit
    STAFF_ALERT_SLACK_POSTS_PER_TENANT_PER_HOUR); an unknown channel raises ValueError.
    """
    if channel == "email":
        limit = STAFF_ALERT_EMAILS_PER_TENANT_PER_HOUR
    elif channel == "slack":
        limit = STAFF_ALERT_SLACK_POSTS_PER_TENANT_PER_HOUR
    else:
        raise ValueError(f"unknown staff alert channel: {channel}")
    try:
        async with acquire_with_tenant(pool, tenant_id) as conn:
            count = await conn.fetchval(
                """SELECT count(*) FROM support_ticket_events
                    WHERE tenant_id = $1
                      AND type = 'notification'
                      AND from_value = ANY($2::text[])
                      AND to_value IN ('sent', 'failed')
                      AND created_at > now() - interval '1 hour'""",
                UUID(str(tenant_id)), [f"{channel}:{k}" for k in (_STAFF_ALERT_KINDS if kind == "staff_customer_reply"
                                        else _STAFF_ALERT_KINDS_WITHOUT_REPLIES)])
        return count < limit
    except Exception as exc:
        logger.warning("support_staff_alert_budget_read_failed error_type=%s", type(exc).__name__)
        return False


async def alert_staff(pool, ticket_id: UUID, tenant_id: str, headline: str, settings: SupportSettings,
                      *, kind: str) -> None:
    """Slack when configured; then, within an hourly per-account limit, the full email to the
    staff address, or else (only if Slack did not deliver) a short email without the
    customer's words to the operations alert address."""
    contact = await _contact(pool, ticket_id, tenant_id)
    if contact is None:
        return
    number = ticket_display_number(contact["number"])
    console = getattr(settings, "staff_console_url", None)
    link = f"{console}/support/{ticket_id}" if console else ""
    service = get_notification_service()
    if await _staff_alert_budget_left(pool, tenant_id, kind, channel="slack"):
        try:
            slack = _outcome(await service.send_slack_notification(
                title=f"{headline}: {number}", message=contact["subject"][:150],
                severity="critical" if contact["priority"] == "urgent" else "warning",
                fields={"Priority": contact["priority"], "Category": contact["category"],
                        "Tenant": contact.get("tenant") or "", "Ticket": link or number}))
        except Exception as exc:
            logger.warning("support_slack_failed error_type=%s", type(exc).__name__)
            slack = "failed"
    else:
        logger.warning("support_staff_slack_suppressed tenant=%s kind=%s limit=%s", str(tenant_id)[:8], kind,
                       STAFF_ALERT_SLACK_POSTS_PER_TENANT_PER_HOUR)
        slack = "suppressed"
    await _record(pool, ticket_id, tenant_id, f"slack:{kind}", slack)
    fallback = getattr(settings, "fallback_alert_email", None)
    if settings.staff_alert_email:
        destination = settings.staff_alert_email
        rendered = _register_templates().render_email(
            "support_staff_alert", number=number, priority=contact["priority"], category=contact["category"],
            headline=headline, link=link, tenant=contact.get("tenant") or "", subject=contact["subject"][:150])
    elif slack != "sent" and fallback:
        destination = fallback
        rendered = _register_templates().render_email(
            "support_staff_alert_minimal", number=number, priority=contact["priority"],
            headline=headline, link=link)
    else:
        return
    if not await _staff_alert_budget_left(pool, tenant_id, kind, channel="email"):
        logger.warning("support_staff_alert_suppressed tenant=%s kind=%s limit=%s", str(tenant_id)[:8], kind,
                       STAFF_ALERT_EMAILS_PER_TENANT_PER_HOUR)
        await _record(pool, ticket_id, tenant_id, f"email:{kind}", "suppressed")
        return
    try:
        email = _outcome(await service.send_email(destination, rendered.subject,
                                                  rendered.body_html, text_body=rendered.body))
    except Exception as exc:
        logger.warning("support_staff_email_failed error_type=%s", type(exc).__name__)
        email = "failed"
    await _record(pool, ticket_id, tenant_id, f"email:{kind}", email)


async def ticket_created(pool, ticket_id: UUID, tenant_id: str, priority: str, settings: SupportSettings) -> None:
    await _email_customer(pool, ticket_id, tenant_id, "support_ticket_created", settings)
    headline = f"New {priority} support ticket" if priority in {"urgent", "high"} else "New support ticket"
    await alert_staff(pool, ticket_id, tenant_id, headline, settings, kind="staff_new_ticket")


async def _ticket_alerted_recently(pool, ticket_id: UUID, tenant_id: str) -> bool:
    """True when this ticket had a staff alert sent in the last REPLY_ALERT_QUIET_MINUTES minutes.

    If the read fails the answer is False: the alert is attempted and the hourly limit
    still protects the mailbox."""
    try:
        async with acquire_with_tenant(pool, tenant_id) as conn:
            value = await conn.fetchval(
                """SELECT 1 FROM support_ticket_events
                    WHERE tenant_id = $1 AND ticket_id = $2
                      AND type = 'notification'
                      AND from_value = ANY($3::text[])
                      AND to_value = 'sent'
                      AND created_at > now() - interval '15 minutes'
                    LIMIT 1""",
                UUID(str(tenant_id)), ticket_id,
                [f"{channel}:{k}" for channel in ("email", "slack") for k in _STAFF_ALERT_KINDS])
        return value is not None
    except Exception as exc:
        logger.warning("support_ticket_alert_recent_read_failed error_type=%s", type(exc).__name__)
        return False


async def customer_replied(pool, ticket_id: UUID, tenant_id: str, settings: SupportSettings) -> None:
    if await _ticket_alerted_recently(pool, ticket_id, tenant_id):
        logger.info("support_reply_alert_skipped ticket=%s reason=recent_alert", str(ticket_id)[:8])
        return
    await alert_staff(pool, ticket_id, tenant_id, "Customer replied", settings, kind="staff_customer_reply")


async def staff_replied(pool, ticket_id: UUID, tenant_id: str, settings: SupportSettings) -> None:
    await _email_customer(pool, ticket_id, tenant_id, "support_staff_reply", settings)


async def ticket_resolved(pool, ticket_id: UUID, tenant_id: str, settings: SupportSettings) -> None:
    await _email_customer(pool, ticket_id, tenant_id, "support_ticket_resolved", settings)
