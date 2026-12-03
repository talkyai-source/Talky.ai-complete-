"""Current provider state, verified ownership, and one caller-owned transaction.

Only provider reads occur here. Financial writes and notification intents are
returned to the webhook receipt transaction; no email or audit send is issued.
"""
from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from uuid import UUID, uuid4

from app.domain.services.billing_checkout import (
    CheckoutAttempts,
    CheckoutError,
    _id,
    _object,
    subscription_period,
)
from app.domain.services.subscription_status import (
    CANCELLED,
    CANCELLED_STATUSES,
    INACTIVE,
    INCOMPLETE_EXPIRED,
    KNOWN_STATUSES,
    SUSPENDED,
    canonical,
)
from app.domain.services.payg import PAYG_PLAN_ID
from app.domain.services.plan_end import end_plan


class BillingStateBusy(RuntimeError):
    """Another transaction is reading/applying this subscription; retry later."""

logger = logging.getLogger(__name__)


class BillingStateReviewRequired(ValueError):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


def invoice_subscription_id(invoice):
    parent = _object(invoice.get("parent"))
    modern = None
    if parent.get("type") == "subscription_details":
        modern = _id(_object(parent.get("subscription_details")).get("subscription"))
    legacy = _id(invoice.get("subscription"))
    if modern and legacy and modern != legacy:
        raise BillingStateReviewRequired("invoice_subscription_conflict")
    return modern or legacy


def validate_paid_invoice_lines(invoice, option):
    """The first payment cannot grant a frozen offer using unrelated line items."""
    lines = _object(invoice.get("lines"))
    if lines.get("has_more") is not False or not isinstance(lines.get("data"), list):
        raise BillingStateReviewRequired("invoice_lines_unconfirmed")
    subscription_lines = []
    for line in lines["data"]:
        parent = _object(line.get("parent"))
        if line.get("type") == "subscription" or parent.get("type") == "subscription_item_details":
            subscription_lines.append(line)
    if not subscription_lines:
        raise BillingStateReviewRequired("invoice_subscription_lines_missing")
    for line in subscription_lines:
        pricing = _object(line.get("pricing"))
        modern_price = _id(_object(pricing.get("price_details")).get("price"))
        legacy_price = _id(line.get("price"))
        if modern_price and legacy_price and modern_price != legacy_price:
            raise BillingStateReviewRequired("invoice_line_price_conflict")
        if ((modern_price or legacy_price) != option["stripe_price_id"]
                or line.get("quantity") != 1 or isinstance(line.get("quantity"), bool)
                or line.get("currency") != option["currency"]):
            raise BillingStateReviewRequired("invoice_line_price_mismatch")


def _result(status, tenant_id=None, *, reason=None, notifications=None):
    return {"status": status, "tenant_id": str(tenant_id) if tenant_id else None,
            "reason": reason, "notifications": notifications or []}


async def _lock(conn, billing, kind, identity):
    if not identity or not isinstance(identity, str):
        raise BillingStateReviewRequired("provider_identity_missing")
    acquired = await conn.fetchval(
        "SELECT pg_try_advisory_xact_lock(hashtextextended($1,0))",
        f"billing:{billing.billing_mode}:{kind}:{identity}",
    )
    if not acquired:
        raise BillingStateBusy("billing_object_busy")


async def _current(billing, resource, identity):
    current = await billing._stripe_call(resource, "retrieve", identity)
    if (current.get("id") != identity
            or billing.billing_mode not in {"live", "test"}
            or current.get("livemode") is not (billing.billing_mode == "live")):
        raise BillingStateReviewRequired("provider_identity_or_mode_mismatch")
    if resource == "Subscription" and canonical(current.get("status")) not in KNOWN_STATUSES:
        raise BillingStateReviewRequired("subscription_status_unknown")
    return current


async def _binding(conn, subscription):
    """Metadata locates new attempts; persisted identities authorize ownership."""
    subscription_id, customer_id = subscription["id"], _id(subscription.get("customer"))
    if not customer_id:
        raise BillingStateReviewRequired("subscription_customer_missing")
    metadata = _object(subscription.get("metadata"))
    attempt = None
    recorded = await conn.fetchrow(
        "SELECT * FROM subscriptions WHERE stripe_subscription_id=$1", subscription_id,
    )
    if metadata.get("request_id"):
        try:
            request_id = str(UUID(metadata["request_id"]))
        except (ValueError, TypeError, AttributeError) as exc:
            raise BillingStateReviewRequired("purchase_identity_invalid") from exc
        attempt = await conn.fetchrow("SELECT * FROM billing_checkout_attempts WHERE id=$1::uuid", request_id)
        if not attempt:
            raise BillingStateReviewRequired("purchase_binding_missing")
        attempt = dict(attempt)
        attempt["snapshot"] = _object(attempt["snapshot"])
        tenant_id = str(attempt["tenant_id"])
        if (attempt["stripe_customer_id"] != customer_id or metadata.get("tenant_id") != tenant_id
                or metadata.get("price_option_id") != str(attempt["price_option_id"])):
            raise BillingStateReviewRequired("purchase_binding_mismatch")
    elif recorded:
        tenant_id = str(recorded["tenant_id"])
    else:
        # Preserve already-bound legacy accounts without manufacturing a new
        # purchase from provider metadata. Ambiguous legacy mappings need review.
        rows = await conn.fetch(
            "SELECT id FROM tenants WHERE stripe_subscription_id=$1 AND stripe_customer_id=$2 LIMIT 2",
            subscription_id, customer_id,
        )
        if len(rows) != 1:
            raise BillingStateReviewRequired("legacy_subscription_unbound")
        tenant_id = str(rows[0]["id"])
    if (recorded and (str(recorded["tenant_id"]) != tenant_id or recorded["stripe_customer_id"] != customer_id)):
        raise BillingStateReviewRequired("stored_subscription_binding_mismatch")
    if metadata.get("tenant_id") not in {None, tenant_id}:
        raise BillingStateReviewRequired("subscription_metadata_mismatch")
    tenant = await conn.fetchrow(
        "SELECT id,plan_id,subscription_status,stripe_customer_id,stripe_subscription_id FROM tenants WHERE id=$1::uuid FOR UPDATE",
        tenant_id,
    )
    if not tenant or tenant["stripe_customer_id"] != customer_id:
        raise BillingStateReviewRequired("tenant_customer_mismatch")
    current = tenant["stripe_subscription_id"] == subscription_id
    if attempt and attempt["status"] != "completed" and tenant["stripe_subscription_id"] is None:
        current = True
    return {"tenant_id": tenant_id, "customer_id": customer_id, "tenant": tenant,
            "recorded": recorded, "attempt": attempt, "current": current}


async def _apply_subscription(conn, billing, subscription, binding, *, session=None, invoice=None):
    tenant_id, customer_id = binding["tenant_id"], binding["customer_id"]
    subscription_id = subscription["id"]
    if not binding["current"]:
        # An old subscription may change its own history, never the replacement
        # currently providing this tenant's access.
        await conn.execute(
            "UPDATE subscriptions SET status=$4,updated_at=NOW() WHERE tenant_id=$1::uuid AND stripe_subscription_id=$2 AND stripe_customer_id=$3",
            tenant_id, subscription_id, customer_id, subscription["status"],
        )
        return _result("ignored", tenant_id, reason="subscription_replaced")
    # Purchase validation (exact item, price and first payment) only decides the
    # FIRST activation. After it, every lifecycle change (renewal, past_due,
    # unpaid, cancel, delete) must reach the tenant even if the provider-side
    # item or price has since changed: rejecting it would leave a cancelled or
    # unpaid tenant active. Later events use the status path below.
    if binding["attempt"] and binding["attempt"]["status"] != "completed":
        if (binding["attempt"]["status"] != "completed"
                and canonical(subscription["status"]) in {CANCELLED, INCOMPLETE_EXPIRED}):
            await conn.execute(
                """UPDATE billing_checkout_attempts SET status='failed',updated_at=NOW()
                   WHERE id=$1::uuid AND tenant_id=$2::uuid AND status IN ('creating','ready','unknown')""",
                str(binding["attempt"]["id"]), tenant_id,
            )
            return _result("handled", tenant_id, reason="initial_subscription_terminal")
        try:
            await CheckoutAttempts(None, billing).sync_subscription(
                subscription, checkout_session=session, paid_invoice=invoice, conn=conn,
            )
        except CheckoutError as exc:
            raise BillingStateReviewRequired(exc.code) from exc
        if (binding["attempt"]["status"] != "completed"
                and not ((session is not None or invoice is not None) and subscription["status"] == "active")):
            return _result("deferred", tenant_id, reason="initial_payment_unconfirmed")
    else:
        attempt = binding["attempt"]
        if attempt and session is not None and attempt.get("stripe_session_id") is None:
            # A paid invoice may have activated the purchase before the
            # checkout response arrived: learn the verified session, no reset.
            try:
                CheckoutAttempts.check_session(session, attempt)
            except CheckoutError as exc:
                raise BillingStateReviewRequired(exc.code) from exc
            await conn.execute(
                """UPDATE billing_checkout_attempts SET stripe_session_id=$3,updated_at=NOW()
                   WHERE id=$1::uuid AND tenant_id=$2::uuid AND stripe_session_id IS NULL""",
                str(attempt["id"]), tenant_id, session["id"],
            )
        start, end = subscription_period(subscription)
        recorded = binding["recorded"] or {}
        plan_id = recorded.get("plan_id") or binding["tenant"]["plan_id"]
        # Stripe's own cancel_at_period_end goes into metadata (merged, so the
        # recorded purchase stays); the API reads it instead of guessing from
        # cancel_at (G9).
        written = await conn.execute(
            """INSERT INTO subscriptions(tenant_id,stripe_subscription_id,stripe_customer_id,plan_id,status,
               current_period_start,current_period_end,cancel_at,canceled_at,metadata)
               VALUES($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,jsonb_build_object('cancel_at_period_end',$10::boolean))
               ON CONFLICT(stripe_subscription_id) DO UPDATE SET status=EXCLUDED.status,
               current_period_start=EXCLUDED.current_period_start,current_period_end=EXCLUDED.current_period_end,
               cancel_at=EXCLUDED.cancel_at,canceled_at=EXCLUDED.canceled_at,
               metadata=COALESCE(subscriptions.metadata,'{}'::jsonb)||EXCLUDED.metadata,updated_at=NOW()
               WHERE subscriptions.tenant_id=EXCLUDED.tenant_id AND subscriptions.stripe_customer_id=EXCLUDED.stripe_customer_id""",
            tenant_id, subscription_id, customer_id, plan_id, subscription["status"], start, end,
            _timestamp(subscription.get("cancel_at")), _timestamp(subscription.get("canceled_at")),
            subscription.get("cancel_at_period_end") is True,
        )
        if written != "INSERT 0 1":
            raise BillingStateReviewRequired("subscription_binding_conflict")
        status = canonical(subscription["status"])
        if _dispute_open(recorded) and status != CANCELLED:
            status = SUSPENDED  # an open chargeback keeps calls off (_apply_dispute)
        if status != CANCELLED:
            await conn.execute(
                """UPDATE tenants SET subscription_status=$4 WHERE id=$1::uuid
                   AND stripe_subscription_id=$2 AND stripe_customer_id=$3
                   AND (subscription_status IS DISTINCT FROM 'suspended' OR $4='suspended')""",
                tenant_id, subscription_id, customer_id, status,
            )
    if canonical(subscription["status"]) == CANCELLED:
        # The plan is over: the account becomes pay as you go and bought minutes stay usable.
        # A chargeback still open keeps calls off, as the status write above does for a live plan.
        await end_plan(conn, tenant_id, stripe_subscription_id=subscription_id, stripe_customer_id=customer_id,
                       ended_status=SUSPENDED if _dispute_open(binding["recorded"]) else INACTIVE)
    return _result("handled", tenant_id)


def _timestamp(value):
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool):
        raise BillingStateReviewRequired("provider_timestamp_invalid")
    return datetime.fromtimestamp(value, UTC)


async def _apply_invoice(conn, billing, event_type, data, *, source_reference=None, details_only=False):
    identity = data.get("id")
    subscription_id = invoice_subscription_id(data)
    if subscription_id:
        await _lock(conn, billing, "subscription", subscription_id)
    else:
        # Discovery alone never authorizes a write. Re-read after the discovered
        # subscription lock so concurrent events cannot apply stale snapshots.
        discovered = await _current(billing, "Invoice", identity)
        subscription_id = invoice_subscription_id(discovered)
        if not subscription_id:
            return _result("ignored", reason="not_subscription_invoice")
        await _lock(conn, billing, "subscription", subscription_id)
    invoice = await _current(billing, "Invoice", identity)
    if invoice_subscription_id(invoice) != subscription_id:
        raise BillingStateReviewRequired("invoice_subscription_changed")
    subscription = await _current(billing, "Subscription", subscription_id)
    if _id(invoice.get("customer")) != _id(subscription.get("customer")):
        raise BillingStateReviewRequired("invoice_customer_mismatch")
    binding = await _binding(conn, subscription)
    tenant_id = binding["tenant_id"]
    if _object(invoice.get("metadata")).get("tenant_id") not in {None, tenant_id}:
        raise BillingStateReviewRequired("invoice_metadata_mismatch")
    if invoice.get("status") not in {"draft", "open", "paid", "uncollectible", "void"}:
        raise BillingStateReviewRequired("invoice_status_unknown")
    if any(not isinstance(invoice.get(key), int) or isinstance(invoice.get(key), bool)
           for key in ("amount_due", "amount_paid")):
        raise BillingStateReviewRequired("invoice_amount_invalid")
    prior_invoice = await conn.fetchrow(
        "SELECT tenant_id,stripe_subscription_id,status,notification_history_known FROM invoices WHERE stripe_invoice_id=$1 FOR UPDATE", identity,
    )
    if prior_invoice and (str(prior_invoice["tenant_id"]) != tenant_id
                          or prior_invoice["stripe_subscription_id"] != subscription_id):
        raise BillingStateReviewRequired("invoice_binding_conflict")
    from app.domain.services.billing_invoice_projection import capture_invoice, store_snapshot
    projection, hydrated = await capture_invoice(
        billing, invoice, source_reference or f"observation:{uuid4()}",
    )
    paid = invoice["status"] == "paid"
    financially_relevant = not details_only and event_type in {"invoice.paid", "invoice.payment_failed"}
    if (financially_relevant and paid and binding["attempt"] and binding["attempt"]["status"] != "completed"
            and hydrated["lines"]["has_more"]):
        # Retry provider reads. Partial display rows cannot authorize access.
        raise BillingStateBusy("invoice_lines_pending")
    first_payment = paid and binding["attempt"] and binding["attempt"]["status"] != "completed"
    result = (await _apply_subscription(conn, billing, subscription, binding, invoice=hydrated if first_payment else None)
              if financially_relevant else _result("handled", tenant_id))
    if details_only:
        stored_invoice_id = await conn.fetchval(
            "SELECT id FROM invoices WHERE stripe_invoice_id=$1 AND tenant_id=$2::uuid", identity, tenant_id,
        )
        if not stored_invoice_id:
            raise BillingStateReviewRequired("invoice_not_recorded")
        await store_snapshot(conn, stored_invoice_id, tenant_id, projection)
        return {**result, "detail_status": projection["detail_status"]}
    stored = await conn.execute(
        """INSERT INTO invoices(stripe_invoice_id,stripe_subscription_id,tenant_id,amount_due,amount_paid,
           currency,status,invoice_pdf,hosted_invoice_url,period_start,period_end,due_date,paid_at,notification_history_known)
           VALUES($1,$2,$3::uuid,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,TRUE)
           ON CONFLICT(stripe_invoice_id) DO UPDATE SET amount_due=EXCLUDED.amount_due,amount_paid=EXCLUDED.amount_paid,
           currency=EXCLUDED.currency,status=EXCLUDED.status,invoice_pdf=EXCLUDED.invoice_pdf,
           hosted_invoice_url=EXCLUDED.hosted_invoice_url,period_start=EXCLUDED.period_start,
           period_end=EXCLUDED.period_end,due_date=EXCLUDED.due_date,paid_at=EXCLUDED.paid_at
           WHERE invoices.tenant_id=EXCLUDED.tenant_id AND invoices.stripe_subscription_id=EXCLUDED.stripe_subscription_id""",
        identity, subscription_id, tenant_id, invoice["amount_due"], invoice["amount_paid"], invoice.get("currency"),
        invoice["status"], invoice.get("invoice_pdf"), invoice.get("hosted_invoice_url"),
        _timestamp(invoice.get("period_start")), _timestamp(invoice.get("period_end")),
        _timestamp(invoice.get("due_date")), _timestamp(_object(invoice.get("status_transitions")).get("paid_at")),
    )
    if stored != "INSERT 0 1":
        raise BillingStateReviewRequired("invoice_binding_conflict")
    stored_invoice_id = await conn.fetchval(
        "SELECT id FROM invoices WHERE stripe_invoice_id=$1 AND tenant_id=$2::uuid", identity, tenant_id,
    )
    await store_snapshot(conn, stored_invoice_id, tenant_id, projection)
    if not financially_relevant:
        return result
    if paid:
        # The first admin's failed-payment key is exactly $1; every other
        # admin's is $1 + ':' + user id. Appending ':' to both sides matches
        # those and nothing else (not another invoice whose id merely starts
        # the same way), as one plain predicate beside the tenant filter.
        await conn.execute(
            """UPDATE billing_webhook_notifications SET status='superseded',updated_at=NOW()
               WHERE tenant_id=$2::uuid
                 AND starts_with(delivery_key || ':', $1::text || ':')
                 AND status IN ('pending','failed_before_send','recipient_missing')""",
            f"invoice:{identity}:payment_failed", tenant_id,
        )
        kind = "invoice_paid"
    elif event_type == "invoice.payment_failed" and invoice["status"] == "open" and subscription["status"] in {"past_due", "incomplete", "unpaid"}:
        kind = "invoice_payment_failed"
    else:
        kind = None
    if kind:
        # Every active tenant admin (canonical owner role, rbac.ROLE_ALIASES)
        # is addressed, oldest account first, at most 5 (QA F3-09; readiness
        # plan: payment emails reach the tenant admin).
        admins = await conn.fetch(
            """SELECT id,email FROM user_profiles
                WHERE tenant_id=$1::uuid AND role='tenant_admin' AND is_active IS NOT FALSE
                ORDER BY created_at ASC NULLS LAST, id
                LIMIT 5""", tenant_id,
        )
        recipients = [(None, admin["email"]) for admin in admins[:1]]
        recipients += [(str(admin["id"]), admin["email"]) for admin in admins[1:]]
        if not recipients:
            recipients = [(None, None)]
        suffix = "paid" if paid else "payment_failed"
        subject = "Payment Received" if paid else "Payment Failed"
        body = ("Your invoice payment has been received. You can review the invoice in Billing."
                if paid else "An invoice payment could not be completed. Please review your payment details in Billing.")
        # A legacy invoice projection proves money state, never that its email
        # was unsent.
        prior_unknown = bool(prior_invoice and not prior_invoice["notification_history_known"]
                             and prior_invoice["status"] == invoice["status"])
        base_key = f"invoice:{identity}:{suffix}"
        result["notifications"] = [{"delivery_key": base_key if user_id is None else f"{base_key}:{user_id}",
                                    "kind": kind, "tenant_id": tenant_id, "recipient": email,
                                    "subject": subject, "body": body,
                                    "prior_delivery_unknown": prior_unknown}
                                   for user_id, email in recipients]
    return result


async def _apply_checkout(conn, billing, event_type, data):
    identity = data.get("id")
    subscription_id = _id(data.get("subscription"))
    await _lock(conn, billing, "subscription" if subscription_id else "checkout", subscription_id or identity)
    session = await _current(billing, "checkout.Session", identity)
    current_subscription = _id(session.get("subscription"))
    if subscription_id and current_subscription != subscription_id:
        raise BillingStateReviewRequired("checkout_subscription_changed")
    if not subscription_id and current_subscription:
        subscription_id = current_subscription
        await _lock(conn, billing, "subscription", subscription_id)
        session = await _current(billing, "checkout.Session", identity)
        if _id(session.get("subscription")) != subscription_id:
            raise BillingStateReviewRequired("checkout_subscription_changed")
    if session.get("mode") != "subscription":
        return _result("ignored", reason="not_subscription_checkout")
    metadata = _object(session.get("metadata"))
    try:
        request_id = str(UUID(metadata.get("request_id")))
    except (ValueError, TypeError, AttributeError) as exc:
        raise BillingStateReviewRequired("legacy_checkout_unreconciled") from exc
    # Match CheckoutAttempts' lock order: tenant first, then attempt. Taking an
    # attempt lock here could deadlock a concurrent saved-customer retry.
    row = await conn.fetchrow("SELECT * FROM billing_checkout_attempts WHERE id=$1::uuid", request_id)
    if not row:
        raise BillingStateReviewRequired("purchase_binding_missing")
    row = dict(row)
    row["snapshot"] = _object(row["snapshot"])
    try:
        CheckoutAttempts.check_session(session, row)
    except CheckoutError as exc:
        raise BillingStateReviewRequired(exc.code) from exc
    tenant_id = str(row["tenant_id"])
    if session.get("status") == "expired":
        await conn.execute(
            """UPDATE billing_checkout_attempts SET status='expired',stripe_session_id=$3,updated_at=NOW()
               WHERE id=$1::uuid AND tenant_id=$2::uuid AND status IN ('creating','ready','unknown')""",
            request_id, tenant_id, identity,
        )
        return _result("handled", tenant_id)
    if not subscription_id:
        return _result("deferred", tenant_id, reason="subscription_unconfirmed")
    subscription = await _current(billing, "Subscription", subscription_id)
    binding = await _binding(conn, subscription)
    if binding["tenant_id"] != tenant_id:
        raise BillingStateReviewRequired("checkout_subscription_tenant_mismatch")
    if session.get("status") == "complete" and session.get("payment_status") == "paid":
        return await _apply_subscription(conn, billing, subscription, binding, session=session)
    # An async-failure notification alone is not a permanent provider terminal
    # receipt. Keep uncertainty until the current subscription is terminal.
    if canonical(subscription.get("status")) in {CANCELLED, INCOMPLETE_EXPIRED}:
        await conn.execute(
            """UPDATE billing_checkout_attempts SET status='failed',updated_at=NOW()
               WHERE id=$1::uuid AND tenant_id=$2::uuid AND status IN ('creating','ready','unknown')""",
            request_id, tenant_id,
        )
        return _result("handled", tenant_id)
    return _result("deferred", tenant_id, reason="payment_unconfirmed")


INVOICE_EVENTS = {"invoice.paid", "invoice.payment_failed", "invoice.finalized", "invoice.updated",
                  "invoice.voided", "invoice.marked_uncollectible"}
CREDIT_NOTE_EVENTS = {"credit_note.created", "credit_note.updated", "credit_note.voided"}
REFUND_EVENTS = {"charge.refunded", "refund.created", "refund.updated", "refund.failed", "charge.refund.updated"}


async def _invoice_for_adjustment(conn, billing, event_type, data):
    """Discover an invoice by provider relationships, never by customer search."""
    if event_type in CREDIT_NOTE_EVENTS:
        note = await _current(billing, "CreditNote", data.get("id"))
        identity = _id(note.get("invoice"))
        adjustment_customer = _id(note.get("customer"))
    else:
        if event_type == "charge.refunded":
            charge = await _current(billing, "Charge", data.get("id"))
        else:
            refund = await billing._stripe_call("Refund", "retrieve", data.get("id"))
            if refund.get("id") != data.get("id") or not _id(refund.get("charge")):
                raise BillingStateReviewRequired("refund_identity_mismatch")
            charge = await _current(billing, "Charge", _id(refund["charge"]))
            if (_id(refund.get("payment_intent")) != _id(charge.get("payment_intent"))
                    or refund.get("currency") != charge.get("currency")):
                raise BillingStateReviewRequired("refund_payment_mismatch")
        identity = _id(charge.get("invoice"))
        adjustment_customer = _id(charge.get("customer"))
        if not identity:
            from app.domain.services.billing_invoice_projection import _pages
            payment_id = _id(charge.get("payment_intent"))
            if not payment_id:
                return None
            payments = await _pages(
                billing, "InvoicePayment", payment={"type": "payment_intent", "payment_intent": payment_id},
                validate=lambda item: (item.get("livemode") is (billing.billing_mode == "live")
                                       and _id(_object(item.get("payment")).get("payment_intent")) == payment_id),
            )
            identities = {_id(item.get("invoice")) for item in payments}
            if not identities:
                return None
            if len(identities) != 1 or None in identities:
                raise BillingStateReviewRequired("refund_invoice_binding_ambiguous")
            identity = identities.pop()
    if not identity or not await conn.fetchval("SELECT id FROM invoices WHERE stripe_invoice_id=$1", identity):
        return None
    current_invoice = await _current(billing, "Invoice", identity)
    if not adjustment_customer or _id(current_invoice.get("customer")) != adjustment_customer:
        raise BillingStateReviewRequired("invoice_adjustment_customer_mismatch")
    return identity


async def refresh_invoice_details(conn, billing, event_type, data, source_reference):
    """Append current verified details only. Never grant access or send notices."""
    if event_type not in INVOICE_EVENTS | CREDIT_NOTE_EVENTS | REFUND_EVENTS:
        return _result("ignored", reason="unsupported_event")
    identity = data.get("id") if event_type in INVOICE_EVENTS else await _invoice_for_adjustment(conn, billing, event_type, data)
    if not identity:
        return _result("ignored", reason="invoice_not_recorded")
    return await _apply_invoice(conn, billing, event_type, {"id": identity},
                                source_reference=source_reference, details_only=True)


DISPUTE_EVENTS = {"charge.dispute.created", "charge.dispute.closed",
                  "charge.dispute.funds_withdrawn", "charge.dispute.updated"}
# An inquiry can escalate on the same dispute object; these events carry that.
_DISPUTE_OPENING_EVENTS = {"charge.dispute.created", "charge.dispute.funds_withdrawn", "charge.dispute.updated"}


def _dispute_open(recorded):
    dispute = _object(_object(recorded).get("metadata")).get("dispute") if recorded else None
    return bool(dispute) and _object(dispute).get("status") == "open"


# Stripe dispute statuses that mean money has moved or is at stake. The
# warning_* statuses are card-network inquiries: nothing is taken back.
_MONEY_DISPUTE_STATUSES = {"needs_response", "under_review", "lost"}

# A dispute suspends the account on the plan's subscription, or (the plan already ended) on the pay as you
# go account it left behind. An account already closed ($5: the cancelled spellings, passed as a
# parameter) is never changed: a later win would otherwise lift an archive or a reversal block.
_Q_SUSPEND_ON_DISPUTE = (
    "UPDATE tenants SET subscription_status=$3 WHERE id=$1::uuid "
    "AND (stripe_subscription_id=$2 OR (stripe_subscription_id IS NULL AND plan_id=$4 "
    "AND COALESCE(subscription_status,'') <> ALL($5::text[])))"
)


async def _overlapping_dispute(conn, billing, tenant, sub_id, metadata, dispute_id, outcome):
    """Keep every concurrent hold. A confirmed loss always owns the cancellation step."""
    primary = _object(metadata.get("dispute"))
    prior, status = primary.get("id"), primary.get("status")
    if not prior or status not in {"open", "lost"}:
        return None
    others = _object(metadata.get("other_open_disputes"))
    if prior == dispute_id:
        if outcome != "cleared" or status != "open" or not others:
            return None
        # This win releases only its own hold. The next outstanding dispute remains in force.
        promoted = next(iter(others))
        others.pop(promoted)
        primary = {"id": promoted, "status": "open"}
    elif outcome == "cleared":
        if dispute_id not in others:
            return None
        others.pop(dispute_id)
    elif outcome == "open":
        if dispute_id in others:
            return _result("ignored", tenant, reason="dispute_already_recorded")
        others[dispute_id] = "open"
    elif outcome == "lost":
        others.pop(dispute_id, None)
        if status == "open":
            others[prior] = "open"
            primary = {"id": dispute_id, "status": "lost"}
        # An earlier confirmed loss must stay available to the worker until Stripe stops charging.
    else:
        return None
    await conn.execute(
        """UPDATE subscriptions SET metadata=metadata || jsonb_build_object(
               'dispute',$3::jsonb,'other_open_disputes',$4::jsonb), updated_at=now()
           WHERE tenant_id=$1::uuid AND stripe_subscription_id=$2""",
        tenant, sub_id, json.dumps(primary), json.dumps(others),
    )
    await conn.execute(_Q_SUSPEND_ON_DISPUTE, tenant, sub_id, SUSPENDED, PAYG_PLAN_ID, sorted(CANCELLED_STATUSES))
    from app.domain.services.stripe_plan_disputes import record_dispute_review
    await record_dispute_review(conn, billing.billing_mode, tenant, dispute_id, "plan_dispute_overlap")
    return _result("handled", tenant, reason="subscription_dispute_overlap")


async def _apply_dispute(conn, billing, event_type, data, source_reference):
    """A chargeback on a plan suspends calls; a won dispute restores them.

    Without this a customer could pay for a yearly plan, take the money back
    by chargeback and keep 12 months of minutes. Top-up disputes are reversed
    by the top-up handler first; a won one gets its minutes back here.
    """
    dispute = await _current(billing, "Dispute", data.get("id"))
    if event_type in _DISPUTE_OPENING_EVENTS and dispute.get("status") not in _MONEY_DISPUTE_STATUSES:
        return _result("ignored", reason="dispute_inquiry")
    charge_id = _id(dispute.get("charge"))
    if not charge_id:
        raise BillingStateReviewRequired("dispute_charge_missing")
    charge = await _current(billing, "Charge", charge_id)
    if (event_type != "charge.dispute.created" and dispute.get("status") in _MONEY_DISPUTE_STATUSES
            and _id(charge.get("payment_intent"))):
        # A chargeback on a minute bundle can first show here: an inquiry that escalated on the same
        # dispute (updated / funds_withdrawn), or a lost close whose earlier notices took nothing back.
        # The bundle handler takes the minutes back at most once per order (TopupService.reverse) and
        # answers "ignored" for a payment that is not a bundle. charge.dispute.created already went
        # through it (BillingService._apply_webhook_event).
        from app.domain.services.billing_topup_events import apply_topup_event  # lazy, as elsewhere here
        bundle = await apply_topup_event(conn, billing, event_type, data, source_reference)
        if bundle["status"] != "ignored":
            return bundle
    if event_type == "charge.dispute.closed":
        payment_id = _id(charge.get("payment_intent"))
        if dispute.get("status") == "won" and payment_id:
            from app.domain.services.topup_service import TopupService
            if await TopupService(None).reinstate_dispute(
                conn, payment_id=payment_id, dispute_id=dispute["id"], event_id=source_reference,
            ):
                return _result("handled", reason="topup_dispute_won")
    identity = await _invoice_for_adjustment(conn, billing, "charge.refunded", {"id": charge_id})
    if not identity:
        return _result("ignored", reason="not_subscription_charge")
    invoice = await conn.fetchrow(
        "SELECT tenant_id, stripe_subscription_id FROM invoices WHERE stripe_invoice_id=$1", identity,
    )
    if not invoice or not invoice["stripe_subscription_id"]:
        return _result("ignored", reason="not_subscription_charge")
    subscription_id, tenant_id = invoice["stripe_subscription_id"], str(invoice["tenant_id"])
    await _lock(conn, billing, "subscription", subscription_id)
    recorded = await conn.fetchrow(
        "SELECT metadata FROM subscriptions WHERE stripe_subscription_id=$1 AND tenant_id=$2::uuid FOR UPDATE",
        subscription_id, tenant_id,
    )
    if recorded is None:
        raise BillingStateReviewRequired("disputed_subscription_unrecorded")
    metadata = _object(recorded["metadata"])
    current = _object(metadata.get("dispute"))
    final_status = dispute.get("status")
    if final_status == "lost":
        outcome = "lost"
    elif event_type in _DISPUTE_OPENING_EVENTS:
        outcome = "open"
    elif final_status in {"won", "warning_closed"}:
        outcome = "cleared"
    else:
        raise BillingStateReviewRequired("dispute_status_unconfirmed")
    overlap = await _overlapping_dispute(conn, billing, tenant_id, subscription_id, metadata, dispute["id"], outcome)
    if overlap is not None:
        return overlap
    if event_type in _DISPUTE_OPENING_EVENTS and dispute.get("status") != "lost":
        if current.get("id") == dispute["id"]:
            # Already stored (open, or already finished): an update never reopens it.
            return _result("ignored", tenant_id, reason="dispute_already_recorded")
        await conn.execute(
            """UPDATE subscriptions SET metadata=COALESCE(metadata,'{}'::jsonb)
                     || jsonb_build_object('dispute', jsonb_build_object('id',$3::text,'status','open')),
                   updated_at=NOW()
               WHERE stripe_subscription_id=$1 AND tenant_id=$2::uuid""",
            subscription_id, tenant_id, dispute["id"],
        )
        await conn.execute(_Q_SUSPEND_ON_DISPUTE, tenant_id, subscription_id, SUSPENDED, PAYG_PLAN_ID,
                           sorted(CANCELLED_STATUSES))
        return _result("handled", tenant_id, reason="subscription_dispute_suspended")
    if final_status == "lost":
        # Stripe confirmed a loss, even if its closing notice arrived out of order.
        # No existing result kind both commits and flags the receipt (review
        # and reconciliation both roll the transaction back), so commit.
        # An inquiry that escalated to a chargeback was never stored open: it
        # is suspended here, on its final status.
        same = current.get("id") == dispute["id"]
        is_open = current.get("status") == "open"
        if (same and not is_open) or (is_open and not same):
            # Already finished, or a different dispute is the open one.
            return _result("ignored", tenant_id, reason="dispute_not_recorded")
        await conn.execute(
            """UPDATE subscriptions SET metadata=COALESCE(metadata,'{}'::jsonb)
                     || jsonb_build_object('dispute', jsonb_build_object('id',$3::text,'status','lost')),
                   updated_at=NOW()
               WHERE stripe_subscription_id=$1 AND tenant_id=$2::uuid""",
            subscription_id, tenant_id, dispute["id"],
        )
        await conn.execute(_Q_SUSPEND_ON_DISPUTE, tenant_id, subscription_id, SUSPENDED, PAYG_PLAN_ID,
                           sorted(CANCELLED_STATUSES))
        logger.error("Subscription dispute not won tenant_id=%s dispute_id=%s status=%s: account stays suspended",
                     tenant_id, dispute["id"], final_status)
        return _result("handled", tenant_id, reason="subscription_dispute_lost")
    if current.get("id") != dispute["id"] or current.get("status") != "open":
        return _result("ignored", tenant_id, reason="dispute_not_recorded")
    subscription = await _current(billing, "Subscription", subscription_id)
    await conn.execute(
        """UPDATE subscriptions SET metadata=COALESCE(metadata,'{}'::jsonb)
                 || jsonb_build_object('dispute', jsonb_build_object('id',$3::text,'status',$4::text)),
               updated_at=NOW()
           WHERE stripe_subscription_id=$1 AND tenant_id=$2::uuid""",
        subscription_id, tenant_id, dispute["id"], "won" if final_status == "won" else "closed",
    )
    restored = canonical(subscription.get("status"))
    # A plan that ended while the dispute was open comes back as pay as you go, not as the old plan.
    ended = restored == CANCELLED
    paypal_status = None
    if ended:
        from app.domain.services.paypal_subscriptions import held_tenant_status  # lazy: import cycle
        # The account has since bought a PayPal plan: that plan is not ours to end, and the status it
        # implies (active, past due, unpaid) is the PayPal module's own mapping, not a guess.
        paypal_status = await held_tenant_status(conn, tenant_id)
    lifted = await conn.execute(
        """UPDATE tenants SET subscription_status=$3
           WHERE id=$1::uuid AND (stripe_subscription_id=$2 OR stripe_subscription_id IS NULL)
             AND subscription_status=$4 AND staff_suspended_at IS NULL""",
        tenant_id, subscription_id, (paypal_status or INACTIVE) if ended else restored, SUSPENDED,
    )
    if lifted != "UPDATE 1":
        # Nothing was lifted: staff hold the account, or it was not suspended any more.
        logger.info("subscription_dispute_won_not_lifted tenant=%s result=%s", str(tenant_id)[:8], lifted)
    if ended and paypal_status is None and lifted == "UPDATE 1":
        # Whichever binding the account has: already pay as you go (no Stripe id), or still on the
        # ended subscription because its deleted event has not been applied yet.
        await end_plan(conn, tenant_id, stripe_subscription_id=None) or await end_plan(
            conn, tenant_id, stripe_subscription_id=subscription_id)
    return _result("handled", tenant_id, reason="subscription_dispute_won")


async def apply_billing_event(conn, billing, event_type, data, *, source_reference=None):
    """Apply one event under the caller's transaction and durable receipt lock."""
    if event_type in INVOICE_EVENTS:
        return await _apply_invoice(conn, billing, event_type, data, source_reference=source_reference)
    if event_type in CREDIT_NOTE_EVENTS | REFUND_EVENTS:
        return await refresh_invoice_details(conn, billing, event_type, data, source_reference or f"observation:{uuid4()}")
    if event_type in DISPUTE_EVENTS:
        return await _apply_dispute(conn, billing, event_type, data, source_reference)
    if event_type in {"checkout.session.completed", "checkout.session.async_payment_succeeded",
                      "checkout.session.expired", "checkout.session.async_payment_failed"}:
        return await _apply_checkout(conn, billing, event_type, data)
    if event_type in {"customer.subscription.created", "customer.subscription.updated", "customer.subscription.deleted"}:
        identity = data.get("id")
        await _lock(conn, billing, "subscription", identity)
        subscription = await _current(billing, "Subscription", identity)
        binding = await _binding(conn, subscription)
        return await _apply_subscription(conn, billing, subscription, binding)
    return _result("ignored", reason="unsupported_event")
