"""
Call History Endpoints
Provides paginated call list and individual call details
"""

import logging
import json
from datetime import date, datetime, time, timedelta, timezone
from uuid import UUID
from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, Field
from typing import Annotated, Any, List, Literal, Optional
from app.core.postgres_adapter import Client
from app.api.v1.validation import ResourceUUID, pagination_offset

from app.api.v1.dependencies import get_db_client, get_current_user, CurrentUser
from app.core.db import DatabasePoolTimeoutError
from app.core.db_utils import acquire_connection, acquire_with_tenant
from app.core.security.rbac import require_permission, Permission
from app.core.security.api_security import rate_limit_dependency
from app.domain.services.call_redial_service import RedialError, preview_redial, request_redial
from app.domain.services.telephony.termination import (
    finalize_proven_inbound_termination,
    mark_termination_pending_and_load_context,
    request_confirmed_hangup,
)
from app.utils.tenant_filter import verify_tenant_access
from app.domain.services.transcript_service import conversation_turns, transcript_text_from_turns
from app.domain.services.caller_identity import caller_identity_projection
from app.domain.services.call_history_cursor import history_scope, encode_history_cursor, decode_history_cursor
from app.domain.services.call_outcomes import FAILED_OUTCOME_LIST
from app.api.v1.workspace_required import require_workspace

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/calls", tags=["calls"])
_require_calls_read = require_permission(Permission.CALLS_READ)


def _json_object(value: Any) -> dict:
    """Normalize JSONB values returned by asyncpg or the REST adapter."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str):
        try:
            decoded = json.loads(value)
            return decoded if isinstance(decoded, dict) else {}
        except (json.JSONDecodeError, TypeError, ValueError):
            return {}
    return {}


def _display_caller_ani(call: Any) -> Optional[str]:
    """Expose inbound ANI only when the carrier did not mark it private."""
    if (call.get("direction") or "outbound") != "inbound":
        return None
    if bool(call.get("caller_ani_private")):
        return None
    value = call.get("caller_ani") or call.get("phone_number")
    return str(value) if value and str(value).lower() != "anonymous" else None


def _route_metadata(call: Any) -> tuple[dict, Optional[str], Optional[str]]:
    snapshot = _json_object(call.get("route_snapshot"))
    inbound_config = _json_object(snapshot.get("inbound_config"))
    route = _json_object(snapshot.get("route"))
    checksum = inbound_config.get("checksum")
    route_id = route.get("assignment_id") or call.get("assignment_id")
    return (
        snapshot,
        str(checksum) if checksum else None,
        str(route_id) if route_id else None,
    )


def _inbound_config_id(call: Any) -> Optional[str]:
    """Return the immutable inbound-config identity pinned at admission.

    ``calls.campaign_id`` always identifies the base campaign.  The inbound
    dashboard route, however, is keyed by ``inbound_campaign_configs.id``.
    Keeping these identities separate avoids broken detail links and prevents
    a mutable assignment lookup from rewriting historical call ownership.
    """
    if (call.get("direction") or "outbound") != "inbound":
        return None
    snapshot = _json_object(call.get("route_snapshot"))
    inbound_config = _json_object(snapshot.get("inbound_config"))
    route = _json_object(snapshot.get("route"))
    value = inbound_config.get("id") or route.get("config_id")
    return str(value) if value else None


def _captured_contact_rows_sql() -> str:
    """Read bounded owned candidates; apply current evidence before selection."""
    return """(SELECT COALESCE(jsonb_agg(to_jsonb(contact)), '[]'::jsonb)
                 FROM (SELECT d.field_key, d.field_type, d.source, d.value,
                              d.normalized_value, d.confirmed, d.confirmed_at,
                              d.validation_status, d.evidence, d.updated_at
                         FROM call_lead_details d
                        WHERE d.call_id = c.id AND d.tenant_id = c.tenant_id
                          AND (d.field_type IN ('phone','email') OR d.field_key IN ('phone','email'))
                          AND NULLIF(BTRIM(COALESCE(d.normalized_value,d.value,'')), '') IS NOT NULL
                          AND COALESCE(d.validation_status,'confirmed')
                              NOT IN ('invalid','cancelled','needs_clarification')
                        ORDER BY (d.field_key IN ('phone','email')) DESC,
                                 (d.source = 'manual_edit') DESC, d.confirmed DESC,
                                 d.updated_at DESC, d.id DESC LIMIT 64) contact)"""


# D5-6: the website's Leads / Issues rule (Talk-Leee calls/page.tsx with
# call-history-workflow.ts classifyCall + callHasCapturedContact), applied
# before paging. These sets mirror the PAGE, not FAILED_OUTCOMES.
_LEAD_OUTCOME_PREFIXES = ["qualified%", "callback%"]
_ISSUE_OUTCOME_PREFIXES = ["no\\_interest%", "disqualified%"]  # "_" is a LIKE wildcard: escaped
_ISSUE_STATUSES = ["busy", "failed", "no_answer"]
_ISSUE_OUTCOMES = ["busy", "failed", "no_answer", "rejected", "timeout", "unavailable"]
_LEAD_OUTCOME_SQL = "LOWER(to_jsonb(c)->'summary_json'->>'outcome')"
# Same validity test as _captured_contact_rows_sql, minus the transcript
# projection (which cannot run in SQL).
_CAPTURED_VALID_SQL = (
    "(%(a)s.field_type IN ('phone','email') OR %(a)s.field_key IN ('phone','email')) "
    "AND COALESCE(%(a)s.validation_status,'confirmed') NOT IN ('invalid','cancelled','needs_clarification')"
)
# A search shorter than this does not read call_lead_details (bounds the scan).
_CAPTURED_SEARCH_MIN_CHARS = 3


def _display_captured_contacts(call: Any) -> dict:
    from app.domain.services.lead_capture_service import project_contact_evidence

    rows = call.get("captured_contact_rows") or []
    if isinstance(rows, str):
        try:
            rows = json.loads(rows)
        except ValueError:
            rows = []
    rows = rows if isinstance(rows, list) else []
    projected = [project_contact_evidence(row, call.get("transcript_json"))
                 for row in rows if isinstance(row, dict)]
    result = {}
    for kind in ("phone", "email"):
        candidates = [row for row in projected
                      if (row.get("field_type") == kind or row.get("field_key") == kind)
                      and str(row.get("normalized_value") or row.get("value") or "").strip()
                      and row.get("validation_status") not in {"invalid", "cancelled", "needs_clarification"}]
        # A superseded confirmed row must not outrank a still-current one.
        candidates.sort(key=lambda row: (row.get("confirmed") is True,
                         row.get("field_key") == kind, str(row.get("updated_at") or "")), reverse=True)
        selected = candidates[0] if candidates else None
        result[f"captured_{kind}"] = str(selected.get("normalized_value") or selected.get("value")).strip() if selected else None
        result[f"captured_{kind}_confirmed"] = selected.get("confirmed") is True if selected else None
    return result


def _display_from_number(call: Any) -> Optional[str]:
    """Project a direction-correct, durable source number."""
    if (call.get("direction") or "outbound") == "inbound":
        return _display_caller_ani(call)
    value = call.get("outbound_from_number")
    return str(value) if value else None


def _media_state(call: Any) -> Optional[str]:
    """Give the UI one stable media state without conflating sub-states."""
    if (call.get("direction") or "outbound") != "inbound":
        return None
    admission = call.get("admission_status")
    processing = call.get("processing_status")
    status = str(call.get("status") or "").lower()
    if admission == "denied":
        return "not_started"
    if processing == "failed":
        return "failed"
    if processing in {"completed", "released"} or status in {
        "ended",
        "completed",
        "failed",
        "cancelled",
    }:
        return "completed"
    if processing == "active" or status in {
        "answered",
        "in_call",
        "ringing",
        "initiated",
    }:
        return "active"
    return "pending"


def _transcript_state(call: Any) -> Optional[str]:
    saved = call.get("transcript_save_state")
    if saved in {"partial", "failed", "unknown"}:
        return saved
    if saved == "complete":
        return "done"
    if (call.get("direction") or "outbound") != "inbound":
        return None
    if bool(call.get("has_transcript")) or bool(call.get("transcript")):
        return "done"
    if call.get("processing_status") == "failed":
        return "failed"
    if call.get("admission_status") == "denied":
        return "not_started"
    return "pending"


def _recording_state(call: Any, snapshot: dict) -> Optional[str]:
    if (call.get("direction") or "outbound") != "inbound":
        return call.get("recording_status")
    current = call.get("recording_status")
    if current:
        return str(current)
    inbound_config = _json_object(snapshot.get("inbound_config"))
    controls = _json_object(snapshot.get("controls"))
    if inbound_config.get("recording_enabled") is False:
        return "disabled"
    if controls.get("recording_enabled") is False:
        return "disabled"
    if call.get("consent_status") == "declined":
        return "declined"
    if call.get("admission_status") == "denied":
        return "not_started"
    return "pending"


def _duration_between(start: Any, end: Any) -> Optional[int]:
    if not start:
        return None
    try:
        start_dt = (
            start
            if isinstance(start, datetime)
            else datetime.fromisoformat(str(start).replace("Z", "+00:00"))
        )
        end_dt = (
            end
            if isinstance(end, datetime)
            else (
                datetime.fromisoformat(str(end).replace("Z", "+00:00"))
                if end
                else datetime.now(timezone.utc)
            )
        )
        if start_dt.tzinfo is None and end_dt.tzinfo is not None:
            end_dt = end_dt.replace(tzinfo=None)
        if start_dt.tzinfo is not None and end_dt.tzinfo is None:
            end_dt = end_dt.replace(tzinfo=start_dt.tzinfo)
        return max(0, int((end_dt - start_dt).total_seconds()))
    except (TypeError, ValueError, OverflowError):
        return None


class CallListItem(BaseModel):
    """Call list item (summary)"""

    id: str
    talklee_call_id: Optional[str] = None
    timestamp: str
    from_number: Optional[str] = None
    to_number: str
    status: str
    duration_seconds: Optional[int] = None
    outcome: Optional[str] = None
    campaign_name: Optional[str] = None
    campaign_id: Optional[str] = None
    summary: Optional[str] = None
    recording_id: Optional[str] = None
    # AI per-call verdict from the post-call summary (e.g. "qualified | …",
    # "callback | …", "no_interest | …") — the "was this call a success" answer.
    lead_outcome: Optional[str] = None
    # The contact the CALLER gave during the call (call_lead_details), as
    # opposed to the line they rang from. 2026-09-25: these were captured and
    # stored (e.g. b97ce4c5 phone +923085397539) but never returned by the
    # list, so a caller who left their number showed only "ext:940007" or
    # "Private caller" and was never marked a hot lead.
    captured_phone: Optional[str] = None
    captured_email: Optional[str] = None
    # False = the caller said it but never confirmed the read-back (shown,
    # labelled unconfirmed); None = no contact captured.
    captured_phone_confirmed: Optional[bool] = None
    captured_email_confirmed: Optional[bool] = None
    # Whether a reviewer has left a voice note on this call. Computed per row by
    # an EXISTS against call_feedback, so it varies with the data instead of
    # defaulting to False forever — a list flag wired to nothing looks identical
    # to a list where nobody has left feedback yet.
    has_feedback: bool = False
    direction: Literal["inbound", "outbound"] = "outbound"
    caller_ani: Optional[str] = None
    called_did: Optional[str] = None
    inbound_campaign_id: Optional[str] = None
    assignment_id: Optional[str] = None
    route_id: Optional[str] = None
    route_version: Optional[int] = None
    config_version: Optional[int] = None
    config_checksum: Optional[str] = None
    admission_status: Optional[str] = None
    admission_reason: Optional[str] = None
    consent_status: Optional[str] = None
    processing_status: Optional[str] = None
    billing_status: Optional[str] = None
    billing_hold_reason: Optional[str] = None
    recording_status: Optional[str] = None
    recording_notice: Optional[str] = None
    recording_transfer_part: Optional[str] = None
    transcript_status: Optional[str] = None
    transcript_save_state: str = "unknown"
    media_state: Optional[str] = None
    # D5-22: the call's own lead's best time to call (same tenant); null without a lead.
    best_time_to_call: Optional[str] = None


class CallDetail(BaseModel):
    """Full call details"""

    caller_id_verified: bool = False
    caller_id_attestation: Optional[Literal["A", "B", "C"]] = None

    id: str
    talklee_call_id: Optional[str] = None
    timestamp: str
    from_number: Optional[str] = None
    to_number: str
    status: str
    duration_seconds: Optional[int] = None
    outcome: Optional[str] = None
    transcript: Optional[str] = None
    recording_id: Optional[str] = None
    campaign_id: Optional[str] = None
    lead_id: Optional[str] = None
    summary: Optional[str] = None
    summary_json: Optional[dict] = None
    campaign_name: Optional[str] = None
    # The contact the CALLER gave during the call, chosen by the same rule as
    # on CallListItem (_display_captured_contacts), so the call page and the
    # call list can never disagree. None = the caller gave none.
    captured_phone: Optional[str] = None
    captured_email: Optional[str] = None
    # False = the caller said it but never confirmed the read-back (shown,
    # labelled unconfirmed); None = no contact captured.
    captured_phone_confirmed: Optional[bool] = None
    captured_email_confirmed: Optional[bool] = None
    direction: Literal["inbound", "outbound"] = "outbound"
    provider: Optional[str] = None
    provider_call_id: Optional[str] = None
    caller_ani: Optional[str] = None
    called_did: Optional[str] = None
    inbound_campaign_id: Optional[str] = None
    assignment_id: Optional[str] = None
    route_id: Optional[str] = None
    route_version: Optional[int] = None
    config_version: Optional[int] = None
    config_checksum: Optional[str] = None
    ingress: Optional[str] = None
    route_snapshot: Optional[dict] = None
    admission_status: Optional[str] = None
    admission_reason: Optional[str] = None
    consent_status: Optional[str] = None
    processing_status: Optional[str] = None
    billing_status: Optional[str] = None
    billing_hold_reason: Optional[str] = None
    reserved_seconds: Optional[int] = None
    recording_status: Optional[str] = None
    recording_notice: Optional[str] = None
    recording_transfer_part: Optional[str] = None
    transcript_status: Optional[str] = None
    transcript_save_state: str = "unknown"
    media_state: Optional[str] = None
    answer_delay_seconds: Optional[int] = None
    conversation_duration_seconds: Optional[int] = None
    billed_duration_seconds: Optional[int] = None
    cost: Optional[float] = None
    transfer_legs: List[dict] = Field(default_factory=list)
    best_time_to_call: Optional[str] = None


class CallListResponse(BaseModel):
    """Paginated call list response"""

    items: List[CallListItem]
    page: int
    page_size: int
    total: Optional[int]
    next_cursor: Optional[str] = None
    # D4-12: whose list this is (as on /events), so the app can check that an
    # alert built from it belongs to the signed-in account.
    tenant_id: Optional[str] = None
    user_id: Optional[str] = None


class CallIssueItem(BaseModel):
    """One durable call-placement or call-processing issue.

    Outbound issues come from ``dialer_jobs`` because their gates fire before
    a ``calls`` row exists. Inbound issues come only from inbound ``calls``
    rows whose durable processing state or terminal pipeline outcome is
    explicitly ``failed``.
    """

    job_id: str
    phone_number: str
    campaign_id: Optional[str] = None
    campaign_name: Optional[str] = None
    status: str
    reason_code: Optional[str] = None
    category: Optional[str] = None
    title: str
    suggestion: str
    severity: str  # error | warning | info
    stage: str
    attempts: int = 0
    updated_at: Optional[str] = None
    # Structured outbound block reason (additive — see
    # app/domain/services/dialer/block_reasons.py). `reason_code` above stays
    # the raw dialer string on outbound and a stable failure-state code on
    # inbound. `block_code` is the stable outbound machine value a UI should
    # switch on, `block_message` the human sentence that says what to do, and
    # `next_eligible_at` the next moment the outbound call can go out.
    block_code: Optional[str] = None
    block_message: Optional[str] = None
    next_eligible_at: Optional[str] = None


class CallIssuesResponse(BaseModel):
    items: List[CallIssueItem]
    server_time: str


async def _list_inbound_call_issues(
    *,
    tenant_id: UUID,
    campaign_id: Optional[str],
    window_minutes: int,
    db_client: Client,
    now_iso: str,
) -> CallIssuesResponse:
    """Read inbound calls with an explicit durable processing or pipeline failure.

    The rejected feed remains the complete audit trail for pre-answer denials,
    after-hours, capacity, and quota outcomes. This view does not duplicate
    them or infer failures from missing media telemetry.
    """

    args: list[Any] = [tenant_id, window_minutes]
    campaign_filter = ""
    if campaign_id:
        try:
            campaign_uuid = UUID(campaign_id)
        except (TypeError, ValueError):
            raise HTTPException(status_code=422, detail="Invalid campaign_id")
        args.append(campaign_uuid)
        campaign_filter = f"AND c.campaign_id = ${len(args)}"

    sql = f"""
        SELECT c.id,
               CASE
                   WHEN c.caller_ani_private THEN COALESCE(c.called_did, '')
                   ELSE COALESCE(NULLIF(c.caller_ani, ''), c.called_did, '')
               END AS phone_number,
               c.campaign_id,
               camp.name AS campaign_name,
               COALESCE(c.status, 'failed') AS status,
               c.processing_status,
               c.outcome,
               COALESCE(c.ended_at, c.updated_at, c.created_at) AS updated_at
        FROM calls c
        LEFT JOIN campaigns camp
          ON camp.id=c.campaign_id AND camp.tenant_id=c.tenant_id
        WHERE c.tenant_id=$1
          AND c.direction='inbound'
          AND c.admission_status='allowed'
          AND (c.processing_status='failed' OR c.outcome='failed')
          AND COALESCE(c.admission_reason, '') <> 'after_hours_closed'
          AND COALESCE(c.ended_at, c.updated_at, c.created_at)
                >= NOW() - make_interval(mins => $2)
          {campaign_filter}
        ORDER BY updated_at DESC, c.id
        LIMIT 50
    """

    try:
        async with acquire_with_tenant(db_client.pool, tenant_id) as conn:
            rows = await conn.fetch(sql, *args)
    except Exception as exc:
        logger.error("list_call_issues inbound failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to list call issues") from exc

    items: List[CallIssueItem] = []
    for row in rows:
        pipeline_failed = (
            str(row["outcome"] or "").strip().lower() == "failed"
            and str(row["processing_status"] or "").strip().lower() != "failed"
        )
        items.append(
            CallIssueItem(
                job_id=str(row["id"]),
                phone_number=str(row["phone_number"] or ""),
                campaign_id=str(row["campaign_id"]) if row["campaign_id"] else None,
                campaign_name=row["campaign_name"],
                status=str(row["status"] or "unknown"),
                reason_code=(
                    "inbound_pipeline_failed"
                    if pipeline_failed
                    else "inbound_processing_failed"
                ),
                category="inbound_pipeline" if pipeline_failed else "inbound_processing",
                title=(
                    "Inbound voice pipeline failed"
                    if pipeline_failed
                    else "Inbound call processing failed"
                ),
                suggestion=(
                    "Review call history and provider logs before asking the caller to retry."
                ),
                severity="error",
                stage="processing",
                attempts=1,
                updated_at=(row["updated_at"].isoformat() if row["updated_at"] else None),
            )
        )

    return CallIssuesResponse(items=items, server_time=now_iso)


class LiveCallItem(BaseModel):
    """Snapshot of one currently-in-flight call for the live panel.

    Shape is intentionally lean — the live panel polls every 2s and
    renders dozens of these. Anything not strictly needed for the live
    row (transcript, recording, full metadata) belongs on CallDetail.
    """

    id: str
    talklee_call_id: Optional[str] = None
    to_number: str
    status: str  # CallState value
    started_at: Optional[str] = None
    answered_at: Optional[str] = None
    ended_at: Optional[str] = None
    duration_seconds: Optional[int] = None
    outcome: Optional[str] = None
    campaign_id: Optional[str] = None
    campaign_name: Optional[str] = None
    lead_id: Optional[str] = None
    caller_id: Optional[str] = None  # the FROM number used
    direction: Literal["inbound", "outbound"] = "outbound"
    caller_ani: Optional[str] = None
    called_did: Optional[str] = None
    admission_status: Optional[str] = None
    consent_status: Optional[str] = None
    processing_status: Optional[str] = None
    termination_status: Literal["none", "requested", "confirmed", "failed"] = "none"
    termination_requested_at: Optional[str] = None
    termination_error: Optional[str] = None
    provider_hangup_requested: Optional[bool] = None
    provider_hangup_confirmed: bool = False


class LiveCallsResponse(BaseModel):
    items: List[LiveCallItem]
    server_time: str  # so the FE can compute elapsed
    # times even if its clock drifts


class RejectedInboundCallItem(BaseModel):
    """One durable pre-answer denial or after-hours rejection."""

    id: str
    source: Literal["pre_row", "call"]
    occurred_at: str
    status: Literal["denied", "after_hours"]
    reason: str
    provider: Optional[str] = None
    provider_call_id: Optional[str] = None
    caller_ani: Optional[str] = None
    called_did: Optional[str] = None
    campaign_id: Optional[str] = None
    campaign_name: Optional[str] = None
    inbound_config_id: Optional[str] = None
    assignment_id: Optional[str] = None


class RejectedInboundCallsResponse(BaseModel):
    items: List[RejectedInboundCallItem]
    page: int
    page_size: int
    total: int
    server_time: str


# Statuses that count as "in flight" for the live panel. Old finalised
# rows (ended/completed/failed) only show up if they ended very recently
# (see `recent_window_seconds` below).
_LIVE_STATUSES = (
    "queued",
    "dialing",
    "ringing",
    "answered",
    "in_call",
    "initiated",
    "termination_pending",
)

# Upper bound on how old a still-"live"-status call may be before we treat it as
# a phantom (crashed worker / missed hangup / stopped campaign) and stop showing
# it. No real AI call runs this long, so anything older is stale DB state, not a
# live call. This is what keeps the panel "exact" — without it a call stuck in
# dialing/in_call lingers in the feed forever.
_LIVE_MAX_AGE_MINUTES = 30


@router.post(
    "/{call_id}/hangup", dependencies=[Depends(require_permission(Permission.CALLS_DELETE))]
)
async def hangup_live_call(
    call_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Terminate one tenant call only after authoritative provider/PBX proof.

    A successful control request is not itself a terminal event.  Billing,
    leases, and the call row remain live when the adapter cannot prove every
    owned channel absent within five seconds; the operator can retry while the
    normal provider callback/watchdog continues to reconcile it.

    THE OUTCOME IS NOT A CONSTANT (fixed 2026-08-03)
    ------------------------------------------------
    This used to write `outcome = COALESCE(outcome, 'agent_hung_up')`
    unconditionally. But the docstring above says what this endpoint is mostly
    used for: clearing phantom stuck rows whose channel is already gone —
    calls that were NEVER ANSWERED. `agent_hung_up` means "the AI agent ended
    a call it was having", and it lives in `call_outcomes.ANSWERED_OUTCOMES`,
    so every phantom an operator cleared was counted as a successful
    conversation on the dashboard, in analytics, and in campaign performance.

    In production this was the single largest outcome bucket — more rows than
    every genuinely answered call combined, every one of them with no
    `answered_at`, no transcript and no recording, inflating the reported
    connect rate to well over twice the truth. The effect is self-reinforcing:
    the more stuck calls the system produces, the better its numbers look.

    Now the outcome follows the evidence — `agent_hung_up` only when the call
    really had been answered, `cancelled` (CallOutcome.CANCELLED: "we hung up
    before answer") otherwise, which classifies as failed.

    It also sets `duration_seconds`, which it never did. An operator ending a
    genuinely live conversation recorded zero billable time for it.
    """
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="No tenant context")
    try:
        tenant_uuid = UUID(str(current_user.tenant_id))
        async with acquire_with_tenant(db_client.pool, str(tenant_uuid)) as conn:
            row = await conn.fetchrow(
                "SELECT external_call_uuid, provider_call_id, provider, direction, "
                "status, started_at, answered_at, campaign_id FROM calls "
                "WHERE id = $1 AND tenant_id = $2",
                UUID(call_id),
                tenant_uuid,
            )
        if not row:
            raise HTTPException(status_code=404, detail="Call not found")

        current_status = str(row["status"] or "")
        from app.domain.services.call_status import TERMINAL_CALL_STATUSES

        terminal_statuses = TERMINAL_CALL_STATUSES
        ext = row["provider_call_id"] or row["external_call_uuid"]
        from app.api.v1.endpoints import telephony_bridge as tb

        try:
            termination_context = await mark_termination_pending_and_load_context(
                db_client.pool,
                call_reference=call_id,
                tenant_id=str(current_user.tenant_id),
            )
        except Exception as exc:  # noqa: BLE001 - fail closed at DB boundary
            logger.error(
                "tenant_call_termination_leg_lookup_failed call=%s err_type=%s",
                call_id,
                type(exc).__name__,
            )
            raise HTTPException(
                status_code=503,
                detail={
                    "error": "termination_context_unavailable",
                    "call_id": call_id,
                    "call_status": current_status,
                    "termination_status": "failed",
                    "provider_hangup_requested": False,
                    "provider_hangup_confirmed": False,
                    "provider_hangup_error": "linked_leg_lookup_failed",
                },
            ) from exc

        proof = await request_confirmed_hangup(
            tb._adapter,
            str(termination_context.provider_call_id or ext or ""),
            expected_provider=termination_context.provider,
            expected_backend=termination_context.control_backend,
            require_backend_identity=True,
            provider_legs=termination_context.provider_legs,
            provider_leg_ids=termination_context.provider_leg_ids,
        )
        if not proof.confirmed:
            error_code = proof.code
            retry_is_durable = current_status not in terminal_statuses
            logger.warning(
                "tenant_call_termination_unconfirmed call=%s code=%s",
                call_id,
                error_code,
            )
            raise HTTPException(
                status_code=(
                    504 if error_code in {"confirmation_timeout", "hangup_unconfirmed"} else 503
                ),
                detail={
                    "error": "termination_unconfirmed",
                    "reason": error_code,
                    "call_id": call_id,
                    "call_status": ("termination_pending" if retry_is_durable else current_status),
                    "termination_status": ("requested" if retry_is_durable else "failed"),
                    "provider_hangup_requested": proof.requested,
                    "provider_hangup_confirmed": False,
                    "provider_hangup_error": proof.error or error_code,
                },
            )

        # Only a proved-absent channel may release inbound parent/transfer
        # leases, billing reservations, the cluster slot, and cleanup ledger.
        # Terminal replay still runs this idempotent finalizer: a stale terminal
        # parent can coexist with an active persisted transfer child after a
        # crash, and the database label is not settlement proof.
        settlement_deferred = False
        if row["direction"] == "inbound" and termination_context.provider_call_id:
            try:
                from app.core.container import get_container

                try:
                    redis_client = getattr(get_container(), "redis", None)
                except Exception:  # local tests/minimal deployments
                    redis_client = None
                await finalize_proven_inbound_termination(
                    db_client.pool,
                    provider_call_id=termination_context.provider_call_id,
                    durable_call_id=call_id,
                    tenant_id=str(current_user.tenant_id),
                    provider=str(row["provider"] or "asterisk"),
                    terminal_status="ended",
                    reason="tenant_operator_hangup",
                    redis_client=redis_client,
                    campaign_id=(str(row["campaign_id"]) if row.get("campaign_id") else None),
                )
            except Exception as exc:
                settlement_deferred = True
                logger.error(
                    "hangup_live_call inbound settlement failed call=%s: %s",
                    call_id,
                    exc,
                )

        # A database terminal state is not provider/PBX evidence. Replays are
        # successful only after the same all-leg proof and shared settlement.
        if current_status in terminal_statuses:
            return {
                "status": "already_terminal",
                "call_id": call_id,
                "call_status": current_status,
                "termination_status": "confirmed",
                "provider_hangup_requested": proof.requested,
                "provider_hangup_confirmed": True,
                "provider_hangup_error": None,
                "settlement_deferred": settlement_deferred,
            }

        if settlement_deferred:
            # PBX truth is confirmed, but logical settlement must remain
            # visibly non-terminal until the durable recovery owner succeeds.
            return {
                "status": "confirmed",
                "call_id": call_id,
                "call_status": "termination_pending",
                "termination_status": "confirmed",
                "provider_hangup_requested": proof.requested,
                "provider_hangup_confirmed": True,
                "provider_hangup_error": None,
                "settlement_deferred": True,
            }

        latest_status = None
        async with acquire_with_tenant(db_client.pool, str(tenant_uuid)) as conn:
            updated = await conn.fetchrow(
                """
                UPDATE calls
                   SET status   = 'ended',
                       ended_at = COALESCE(ended_at, NOW()),
                       outcome  = COALESCE(
                           outcome,
                           CASE WHEN answered_at IS NOT NULL
                                      OR status IN ('answered', 'in_call')
                                THEN 'agent_hung_up'
                                ELSE 'cancelled'
                           END
                       ),
                       duration_seconds = COALESCE(
                           duration_seconds,
                           CASE WHEN answered_at IS NOT NULL
                                THEN GREATEST(
                                    0,
                                    EXTRACT(EPOCH FROM (NOW() - answered_at))::int
                                )
                                ELSE NULL
                           END
                       ),
                       updated_at = NOW()
                 WHERE id = $1
                   AND tenant_id = $2
                   AND status <> ALL($3::text[])
                 RETURNING status
                """,
                UUID(call_id),
                tenant_uuid,
                list(terminal_statuses),
            )
        if not updated:
            async with acquire_with_tenant(db_client.pool, str(tenant_uuid)) as conn:
                latest_status = await conn.fetchval(
                    "SELECT status FROM calls WHERE id = $1 AND tenant_id = $2",
                    UUID(call_id),
                    tenant_uuid,
                )
            if str(latest_status or "") not in terminal_statuses:
                raise HTTPException(
                    status_code=409,
                    detail={"error": "termination_state_conflict", "call_id": call_id},
                )
        final_status = str(updated["status"] if updated else latest_status or "ended")
        return {
            "status": "confirmed",
            "call_id": call_id,
            "call_status": final_status,
            "termination_status": "confirmed",
            "provider_hangup_requested": proof.requested,
            "provider_hangup_confirmed": True,
            "provider_hangup_error": None,
            "settlement_deferred": settlement_deferred,
        }
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("hangup_live_call failed call=%s: %s", call_id, exc)
        raise HTTPException(status_code=500, detail="Failed to hang up call")


@router.get(
    "/live",
    response_model=LiveCallsResponse,
    dependencies=[Depends(_require_calls_read)],
)
async def list_live_calls(
    campaign_id: Optional[UUID] = Query(
        None,
        description="If set, restrict to this campaign. Otherwise all of the user's calls in flight.",
    ),
    direction: Optional[Literal["inbound", "outbound"]] = Query(
        None, description="If set, restrict the live feed by call direction."
    ),
    recent_window_seconds: int = Query(
        60,
        ge=0,
        le=600,
        description="Also include calls that ended within this many seconds. "
        "Keeps the panel showing the outcome briefly before the row vanishes.",
    ),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Snapshot of every call currently in flight for the tenant.

    Designed to be polled every 1-2s by a frontend live panel. Returns
    the union of:
      * calls whose status is one of `_LIVE_STATUSES`, and
      * calls that ended within `recent_window_seconds` seconds.

    Tenant scope is enforced in SQL and the SELECT runs through the
    RLS-protected pool — the same defence-in-depth pattern the list endpoint
    uses.
    """
    if not current_user.tenant_id:
        return LiveCallsResponse(items=[], server_time=datetime.now(timezone.utc).isoformat())

    placeholders = ", ".join(f"${i+1}" for i in range(len(_LIVE_STATUSES)))
    # Note: status IN (...) OR (ended within window) — single SELECT
    # so the panel gets a coherent snapshot.
    args: list = list(_LIVE_STATUSES)
    args.append(current_user.tenant_id)
    args.append(recent_window_seconds)
    extra_filters: list[str] = []
    if campaign_id:
        extra_filters.append(f"c.campaign_id = ${len(args) + 1}")
        args.append(campaign_id)
    if direction:
        extra_filters.append(f"c.direction = ${len(args) + 1}")
        args.append(direction)
    where_extra = "".join(f" AND {condition}" for condition in extra_filters)

    sql = f"""
        SELECT c.id, c.talklee_call_id, c.phone_number AS to_number,
               c.status, c.started_at, c.answered_at, c.ended_at,
               c.duration_seconds, c.outcome, c.campaign_id, c.lead_id,
               camp.name AS campaign_name,
               (SELECT leg.from_number FROM call_legs leg
                 WHERE leg.call_id = c.id AND leg.direction = 'outbound'
                   AND NULLIF(BTRIM(leg.from_number), '') IS NOT NULL
                 ORDER BY leg.created_at, leg.id LIMIT 1) AS caller_id,
               c.direction, c.caller_ani, c.caller_ani_private,
               c.called_did, c.admission_status, c.consent_status,
               c.processing_status, c.updated_at
        FROM   calls c
        LEFT   JOIN campaigns camp
               ON camp.id = c.campaign_id AND camp.tenant_id = c.tenant_id
        WHERE  c.tenant_id = ${len(_LIVE_STATUSES) + 1}
          AND  c.is_test IS NOT TRUE
          AND  (
                  (c.status IN ({placeholders})
                   AND COALESCE(c.started_at, c.created_at)
                       >= NOW() - make_interval(mins => {_LIVE_MAX_AGE_MINUTES}))
                  OR (c.ended_at IS NOT NULL
                      AND c.ended_at >= NOW() - make_interval(secs => ${len(_LIVE_STATUSES) + 2}))
                )
          {where_extra}
        ORDER BY COALESCE(c.started_at, c.created_at) DESC
        LIMIT  100
    """

    try:
        # RLS is enforced (the app role is no longer BYPASSRLS), so the
        # connection must carry the tenant GUC or the policy filters every
        # row out and this endpoint silently returns an empty live panel.
        # The tenant is known here — it is the caller's own — so scope to it
        # rather than bypassing.
        async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
            rows = await conn.fetch(sql, *args)
    except Exception as exc:
        logger.error("list_live_calls failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to list live calls")

    items: List[LiveCallItem] = []
    for r in rows:
        row_status = str(r["status"] or "unknown")
        termination_requested = row_status == "termination_pending"
        items.append(
            LiveCallItem(
                id=str(r["id"]),
                talklee_call_id=r["talklee_call_id"],
                to_number=r["to_number"] or "",
                status=row_status,
                started_at=r["started_at"].isoformat() if r["started_at"] else None,
                answered_at=r["answered_at"].isoformat() if r["answered_at"] else None,
                ended_at=r["ended_at"].isoformat() if r["ended_at"] else None,
                duration_seconds=r["duration_seconds"],
                outcome=r["outcome"],
                campaign_id=str(r["campaign_id"]) if r["campaign_id"] else None,
                campaign_name=r["campaign_name"],
                lead_id=str(r["lead_id"]) if r["lead_id"] else None,
                caller_id=r["caller_id"] if (r["direction"] or "outbound") == "outbound" else None,
                direction=r["direction"] or "outbound",
                caller_ani=_display_caller_ani(r),
                called_did=r["called_did"],
                admission_status=r["admission_status"],
                consent_status=r["consent_status"],
                processing_status=r["processing_status"],
                termination_status=("requested" if termination_requested else "none"),
                termination_requested_at=(
                    r["updated_at"].isoformat()
                    if termination_requested and r["updated_at"]
                    else None
                ),
                termination_error=None,
                # The durable row proves intent/retry ownership, not whether the
                # process got as far as dispatching DELETE before it crashed.
                provider_hangup_requested=None,
                provider_hangup_confirmed=False,
            )
        )

    return LiveCallsResponse(
        items=items,
        server_time=datetime.now(timezone.utc).isoformat(),
    )


@router.get(
    "/rejected",
    response_model=RejectedInboundCallsResponse,
    dependencies=[Depends(_require_calls_read)],
)
async def list_rejected_inbound_calls(
    page: int = Query(1, ge=1, le=10001),
    page_size: int = Query(50, ge=1, le=100),
    campaign_id: Optional[UUID] = Query(None),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """List every tenant-owned inbound rejection from both durable sources.

    Early denials have no billable ``calls`` row and come from
    ``inbound_rejections``. Capacity/minutes denials and the configured
    after-hours hangup path do have a calls row. The explicit union prevents
    "who called while we were closed?" from silently returning an empty list.
    """
    offset = pagination_offset(page, page_size)
    if not current_user.tenant_id:
        return RejectedInboundCallsResponse(
            items=[],
            page=page,
            page_size=page_size,
            total=0,
            server_time=datetime.now(timezone.utc).isoformat(),
        )

    tenant_id = UUID(str(current_user.tenant_id))
    params: list[Any] = [tenant_id]
    campaign_filter = ""
    if campaign_id is not None:
        params.append(campaign_id)
        campaign_filter = f"WHERE rejected.campaign_id = ${len(params)}"
    params.extend([page_size, offset])
    limit_index = len(params) - 1
    offset_index = len(params)

    sql = f"""
        WITH rejected AS (
            SELECT r.id,
                   'pre_row'::text AS source,
                   r.occurred_at,
                   'denied'::text AS status,
                   r.reason,
                   r.provider,
                   r.provider_call_id,
                   r.caller_ani,
                   r.caller_ani_private,
                   r.called_did,
                   r.campaign_id,
                   camp.name AS campaign_name,
                   r.inbound_config_id,
                   r.assignment_id
            FROM inbound_rejections r
            LEFT JOIN campaigns camp
              ON camp.id=r.campaign_id AND camp.tenant_id=r.tenant_id
            WHERE r.tenant_id=$1
              AND r.retention_until >= NOW()

            UNION ALL

            SELECT c.id,
                   'call'::text AS source,
                   COALESCE(c.ended_at, c.updated_at, c.created_at) AS occurred_at,
                   CASE WHEN c.admission_reason='after_hours_closed'
                        THEN 'after_hours' ELSE 'denied' END AS status,
                   COALESCE(c.admission_reason, 'admission_denied') AS reason,
                   c.provider,
                   c.provider_call_id,
                   c.caller_ani,
                   c.caller_ani_private,
                   c.called_did,
                   c.campaign_id,
                   camp.name AS campaign_name,
                   NULL::uuid AS inbound_config_id,
                   c.assignment_id
            FROM calls c
            LEFT JOIN campaigns camp
              ON camp.id=c.campaign_id AND camp.tenant_id=c.tenant_id
            WHERE c.tenant_id=$1
              AND c.direction='inbound'
              AND (
                    c.admission_status='denied'
                    OR c.admission_reason='after_hours_closed'
                  )
        )
        SELECT rejected.*, COUNT(*) OVER() AS total_rows
        FROM rejected
        {campaign_filter}
        ORDER BY rejected.occurred_at DESC, rejected.id
        LIMIT ${limit_index} OFFSET ${offset_index}
    """

    try:
        async with acquire_with_tenant(db_client.pool, tenant_id) as conn:
            rows = await conn.fetch(sql, *params)
    except Exception as exc:
        logger.error("list_rejected_inbound_calls failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to list rejected inbound calls")

    items = [
        RejectedInboundCallItem(
            id=str(row["id"]),
            source=row["source"],
            occurred_at=row["occurred_at"].isoformat(),
            status=row["status"],
            reason=row["reason"],
            provider=row["provider"],
            provider_call_id=row["provider_call_id"],
            caller_ani=(None if row["caller_ani_private"] else row["caller_ani"]),
            called_did=row["called_did"],
            campaign_id=str(row["campaign_id"]) if row["campaign_id"] else None,
            campaign_name=row["campaign_name"],
            inbound_config_id=(str(row["inbound_config_id"]) if row["inbound_config_id"] else None),
            assignment_id=(str(row["assignment_id"]) if row["assignment_id"] else None),
        )
        for row in rows
    ]
    total = int(rows[0]["total_rows"]) if rows else 0
    return RejectedInboundCallsResponse(
        items=items,
        page=page,
        page_size=page_size,
        total=total,
        server_time=datetime.now(timezone.utc).isoformat(),
    )


@router.get(
    "/issues",
    response_model=CallIssuesResponse,
    dependencies=[Depends(_require_calls_read)],
)
async def list_call_issues(
    campaign_id: Optional[str] = Query(None, description="If set, restrict to this campaign."),
    window_minutes: int = Query(
        60,
        ge=1,
        le=1440,
        description="How far back to look for stuck/failed dial attempts.",
    ),
    direction: Literal["outbound", "inbound"] = Query(
        "outbound",
        description="Issue source direction. Defaults to the existing outbound dialer feed.",
    ),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Recent durable call issues for one direction.

    Outbound remains the default and retains its existing dialer-job behavior.
    Inbound uses only calls whose persisted processing state is ``failed``; it
    does not manufacture media telemetry or duplicate rejected-call outcomes.

    Staleness guards — a fixed problem must disappear, not linger:
      * A later successful call for the same lead supersedes the issue
        (``NOT EXISTS`` newer ``calls`` row).
      * ``out_of_minutes`` is dropped if the tenant now has minutes again.
      * ``campaign_stopped``, ``campaign_not_runnable:<status>`` (the gate's
        stored form) and ``campaign_paused`` are dropped if the campaign is
        now running.
    One card per phone number (the latest unresolved attempt), tenant-scoped.
    """
    from datetime import datetime, timezone
    from app.domain.services.call_issue_advice import advise

    now_iso = datetime.now(timezone.utc).isoformat()
    if not current_user.tenant_id:
        return CallIssuesResponse(items=[], server_time=now_iso)

    if direction == "inbound":
        return await _list_inbound_call_issues(
            tenant_id=UUID(str(current_user.tenant_id)),
            campaign_id=campaign_id,
            window_minutes=window_minutes,
            db_client=db_client,
            now_iso=now_iso,
        )

    args: list = [current_user.tenant_id, window_minutes]
    where_campaign = ""
    if campaign_id:
        args.append(campaign_id)
        where_campaign = f" AND dj.campaign_id = ${len(args)}"

    # DISTINCT ON (phone_number) → one (latest) issue per number. The
    # NOT EXISTS drops any number that has since placed a real call (the
    # dialer only writes a `calls` row on a successful originate), so
    # "the call is going through now" never shows a stale failure.
    sql = f"""
        SELECT DISTINCT ON (dj.phone_number)
               dj.id, dj.phone_number, dj.campaign_id, dj.lead_id, dj.status,
               dj.last_outcome, dj.last_error, dj.failure_category,
               dj.failure_reason, dj.attempt_number, dj.updated_at,
               camp.name AS campaign_name, camp.status AS campaign_status,
               camp.calling_config AS calling_config
        FROM   dialer_jobs dj
        LEFT   JOIN campaigns camp
               ON camp.id = dj.campaign_id AND camp.tenant_id = dj.tenant_id
        WHERE  dj.tenant_id = $1
          AND  dj.updated_at >= NOW() - make_interval(mins => $2)
          AND  dj.status NOT IN ('completed', 'goal_achieved')
          AND  (dj.failure_reason IS NOT NULL OR dj.last_error IS NOT NULL)
          -- Self-clearing PACING deferrals are normal dialer operation
          -- (inter-call gap, batch slot, per-account rate limiter). They
          -- retry on their own within seconds/minutes and need no operator
          -- action — surfacing one card per lead flooded the panel with
          -- hundreds of "issues" on any healthy paced campaign.
          AND  COALESCE(dj.failure_reason, dj.last_error, '')
                 NOT IN ('call_gap', 'batch_capacity', 'tenant_gap',
                         'platform_gap', 'platform_at_capacity',
                         'call_guard_throttled', 'call_guard_queued',
                         'destination_busy', 'deal_concurrency',
                         'contact_permission_missing')
          AND  NOT EXISTS (
                 SELECT 1 FROM calls c2
                 WHERE c2.lead_id = dj.lead_id
                   AND c2.tenant_id = dj.tenant_id
                   AND c2.created_at > dj.updated_at
               )
          {where_campaign}
        ORDER BY dj.phone_number, dj.updated_at DESC
    """

    try:
        async with acquire_with_tenant(db_client.pool, str(current_user.tenant_id)) as conn:
            rows = await conn.fetch(sql, *args)
    except Exception as exc:
        logger.error("list_call_issues failed: %s", exc)
        raise HTTPException(status_code=500, detail="Failed to list call issues")

    # Re-validate the two account-level conditions LIVE so a fixed problem
    # (added minutes, started the campaign) clears immediately instead of
    # waiting out the window. Minutes is one cheap lookup for the tenant.
    minutes_ok = True
    try:
        from app.domain.services.minutes_quota import tenant_minutes_status

        meter = await tenant_minutes_status(current_user.tenant_id)
        minutes_ok = meter.state != "unavailable" and not meter.exhausted
    except Exception:
        minutes_ok = False  # Unavailable metering cannot prove a recorded issue resolved.

    # Effective calling rules per campaign, so a schedule issue can quote the
    # user's OWN window ("Mon & Fri, 14:00-17:00 Europe/London") and compute
    # the next eligible time. One tenant-rules lookup for the whole request;
    # the per-campaign overlay comes from the calling_config already selected
    # above. Best-effort — a lookup problem just yields a generic message.
    from app.domain.models.calling_rules import CallingRules
    from app.domain.services.dialer.block_reasons import classify
    from app.domain.services.dialer.campaign_schedule import effective_rules

    tenant_rules = CallingRules.default()
    try:
        async with acquire_with_tenant(db_client.pool, str(current_user.tenant_id)) as conn:
            raw_rules = await conn.fetchval(
                "SELECT calling_rules FROM tenants WHERE id = $1::uuid",
                current_user.tenant_id,
            )
        if raw_rules:
            if isinstance(raw_rules, str):
                import json as _json

                raw_rules = _json.loads(raw_rules)
            if isinstance(raw_rules, dict):
                tenant_rules = CallingRules.from_dict(raw_rules)
    except Exception as exc:  # noqa: BLE001
        logger.debug("list_call_issues: tenant calling_rules lookup failed: %s", exc)

    def _rules_for(row) -> CallingRules:
        cfg = row["calling_config"] if "calling_config" in row.keys() else None
        if isinstance(cfg, str):
            try:
                import json as _json

                cfg = _json.loads(cfg)
            except Exception:  # noqa: BLE001
                cfg = None
        return effective_rules(tenant_rules, cfg if isinstance(cfg, dict) else None)

    items: List[CallIssueItem] = []
    for r in rows:
        reason = r["failure_reason"] or r["last_error"] or r["status"]
        low = (reason or "").lower()
        # Drop resolved account-level conditions.
        if "out_of_minutes" in low and minutes_ok:
            continue
        if r["campaign_status"] in ("running", "active") and any(
            code in low for code in ("campaign_stopped", "campaign_not_runnable", "campaign_paused")
        ):
            continue
        category = r["failure_category"]
        adv = advise(reason, category=category)
        try:
            blocked = classify(reason, rules=_rules_for(r))
        except Exception as exc:  # noqa: BLE001 — enrichment must never 500
            logger.debug("list_call_issues: classify failed reason=%r: %s", reason, exc)
            blocked = None
        items.append(
            CallIssueItem(
                job_id=str(r["id"]),
                phone_number=r["phone_number"] or "",
                campaign_id=str(r["campaign_id"]) if r["campaign_id"] else None,
                campaign_name=r["campaign_name"],
                status=r["status"] or "unknown",
                reason_code=reason,
                category=category,
                title=adv.title,
                suggestion=adv.suggestion,
                severity=adv.severity,
                stage=adv.stage,
                attempts=r["attempt_number"] or 0,
                updated_at=r["updated_at"].isoformat() if r["updated_at"] else None,
                block_code=blocked.code.value if blocked else None,
                block_message=blocked.message if blocked else None,
                next_eligible_at=(
                    blocked.next_eligible_at.isoformat()
                    if blocked and blocked.next_eligible_at
                    else None
                ),
            )
        )

    # Newest first across all numbers (DISTINCT ON forced phone_number order).
    items.sort(key=lambda it: it.updated_at or "", reverse=True)
    return CallIssuesResponse(items=items[:50], server_time=now_iso)


@router.get(
    "/",
    response_model=CallListResponse,
    dependencies=[Depends(_require_calls_read)],
)
async def list_calls(
    page: int = Query(1, ge=1, le=10001, description="Page number"),
    page_size: int = Query(20, ge=1, le=100, description="Items per page"),
    status: Optional[str] = Query(None, description="Filter by status"),
    direction: Optional[Literal["inbound", "outbound"]] = Query(
        None, description="Filter by call direction."
    ),
    inbound_campaign_id: Optional[UUID] = Query(
        None,
        description="Restrict to one inbound campaign; implies direction=inbound.",
    ),
    from_date: Optional[str] = Query(None, alias="from", description="Start date (YYYY-MM-DD)"),
    to_date: Optional[str] = Query(None, alias="to", description="End date (YYYY-MM-DD)"),
    search: Annotated[Optional[str], Query(max_length=200, description="Literal phone, DID or campaign text")] = None,
    pagination: Annotated[Literal["offset", "cursor"], Query(description="Cursor mode omits the expensive total count")] = "offset",
    cursor: Annotated[Optional[str], Query(max_length=1024, description="Continue the same tenant and filters")] = None,
    failed: Annotated[Optional[bool], Query(
        description="true: only calls that did not reach a live human (no answer, busy, "
                    "voicemail, ...); false: only calls that did or have no outcome yet")] = None,
    since: Annotated[Optional[datetime], Query(
        description="Only calls created after this instant (ISO 8601; no zone means UTC)")] = None,
    lead_filter: Annotated[Optional[Literal["leads", "issues"]], Query(
        description="leads: captured a phone/email or lead_outcome qualified*/callback*; "
                    "issues: failed call or lead_outcome no_interest*/disqualified*. "
                    "Applied before paging.")] = None,
    changed_since: Annotated[Optional[datetime], Query(
        description="Only calls whose row changed at or after this instant (ISO 8601; no zone "
                    "means UTC), newest change first. Page-number paging only: cannot be "
                    "combined with a cursor.")] = None,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """
    Get paginated list of calls.

    Used by: /dashboard/history page.

    Query params:
        - page: Page number (1-indexed)
        - page_size: Items per page (max 100)
        - status: Filter by call status
        - from: Start date filter
        - to: End date filter
    """
    require_workspace(current_user)
    cursor_mode = pagination == "cursor" or cursor is not None
    if changed_since is not None and cursor_mode:
        raise HTTPException(422, "changed_since cannot be combined with cursor pagination")
    if cursor_mode and page != 1:
        raise HTTPException(422, "Cursor pagination cannot be combined with a page number")
    if search is not None and (len(search) > 200 or any(ord(c) < 32 or 127 <= ord(c) <= 159 or 0xD800 <= ord(c) <= 0xDFFF for c in search)):
        raise HTTPException(422, "Invalid call history search")
    search = search.strip() if search else None
    offset = pagination_offset(page, page_size)
    scope_filters = {
        "status": status, "direction": direction, "inbound_campaign_id": str(inbound_campaign_id) if inbound_campaign_id else None,
        "from": from_date, "to": to_date, "search": search,
    }
    # D4-11: only when given, so cursors issued before these filters stay valid.
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=timezone.utc)
    if failed is not None:
        scope_filters["failed"] = failed
    if since is not None:
        scope_filters["since"] = since.isoformat()
    if lead_filter is not None:
        scope_filters["lead_filter"] = lead_filter
    if changed_since is not None and changed_since.tzinfo is None:
        changed_since = changed_since.replace(tzinfo=timezone.utc)
    scope = history_scope(str(current_user.tenant_id), scope_filters)
    try:
        boundary = decode_history_cursor(cursor, scope) if cursor is not None else None
    except ValueError:
        raise HTTPException(422, "Invalid call history cursor for these filters") from None
    # asyncpg will not coerce strings for a timestamptz parameter, so parse the
    # dates here (a bad value is the caller's error, not a 500).
    from_bound: Optional[datetime] = None
    to_bound: Optional[datetime] = None
    try:
        if from_date:
            from_bound = datetime.combine(
                date.fromisoformat(from_date), time.min, tzinfo=timezone.utc
            )
        if to_date:
            # Inclusive calendar day: everything before midnight of the next day.
            to_bound = datetime.combine(
                date.fromisoformat(to_date) + timedelta(days=1), time.min, tzinfo=timezone.utc
            )
    except ValueError:
        raise HTTPException(
            status_code=400, detail="from and to must be dates in YYYY-MM-DD format"
        )
    try:
        import uuid as _uuid

        tenant_uuid = _uuid.UUID(str(current_user.tenant_id))

        conditions = ["c.tenant_id = $1"]
        params: list = [tenant_uuid]
        idx = 2

        if status:
            conditions.append(f"c.status = ${idx}")
            params.append(status)
            idx += 1
        if direction:
            conditions.append(f"c.direction = ${idx}")
            params.append(direction)
            idx += 1
        if inbound_campaign_id:
            conditions.append("c.direction = 'inbound'")
            conditions.append(
                f"COALESCE(c.route_snapshot #>> '{{inbound_config,id}}', "
                f"c.route_snapshot #>> '{{route,config_id}}') = ${idx}::text"
            )
            params.append(str(inbound_campaign_id))
            idx += 1
        if from_bound is not None:
            conditions.append(f"c.created_at >= ${idx}")
            params.append(from_bound)
            idx += 1
        if to_bound is not None:
            conditions.append(f"c.created_at < ${idx}")
            params.append(to_bound)
            idx += 1
        if failed is not None:
            # D4-11: the one definition of a failed call (did not reach a person).
            match = f"c.outcome = ANY(${idx}::text[])"
            conditions.append(match if failed else f"(c.outcome IS NULL OR NOT {match})")
            params.append(FAILED_OUTCOME_LIST)
            idx += 1
        if since is not None:
            conditions.append(f"c.created_at > ${idx}")
            params.append(since)
            idx += 1

        if lead_filter == "leads":
            conditions.append(
                "(EXISTS (SELECT 1 FROM call_lead_details d WHERE d.call_id = c.id "
                "AND d.tenant_id = c.tenant_id AND " + _CAPTURED_VALID_SQL % {"a": "d"}
                + " AND NULLIF(BTRIM(COALESCE(d.normalized_value,d.value,'')), '') IS NOT NULL) "
                f"OR {_LEAD_OUTCOME_SQL} LIKE ANY(${idx}::text[]))"
            )
            params.append(_LEAD_OUTCOME_PREFIXES)
            idx += 1
        elif lead_filter == "issues":
            conditions.append(
                f"(LOWER(BTRIM(c.status)) = ANY(${idx}::text[]) "
                f"OR LOWER(BTRIM(c.outcome)) = ANY(${idx + 1}::text[]) "
                f"OR {_LEAD_OUTCOME_SQL} LIKE ANY(${idx + 2}::text[]))"
            )
            params.extend([_ISSUE_STATUSES, _ISSUE_OUTCOMES, _ISSUE_OUTCOME_PREFIXES])
            idx += 3
        if changed_since is not None:
            conditions.append(f"c.updated_at >= ${idx}")
            params.append(changed_since)
            idx += 1

        if search:
            # D5-6: the page also matches the contact the caller gave. Read from
            # call_lead_details for this call and tenant only, and only for a
            # search long enough to be selective.
            captured_search = ""
            if len(search) >= _CAPTURED_SEARCH_MIN_CHARS:
                captured_search = (
                    " OR EXISTS (SELECT 1 FROM call_lead_details sd WHERE sd.call_id = c.id "
                    "AND sd.tenant_id = c.tenant_id AND " + _CAPTURED_VALID_SQL % {"a": "sd"}
                    + f" AND (sd.normalized_value ILIKE ${idx} ESCAPE '\\' "
                    f"OR sd.value ILIKE ${idx} ESCAPE '\\'))"
                )
            conditions.append(
                f"(c.phone_number ILIKE ${idx} ESCAPE '\\' OR c.caller_ani ILIKE ${idx} ESCAPE '\\' "
                f"OR c.called_did ILIKE ${idx} ESCAPE '\\' OR EXISTS (SELECT 1 FROM campaigns searched "
                f"WHERE searched.id = c.campaign_id AND searched.tenant_id = c.tenant_id "
                f"AND searched.name ILIKE ${idx} ESCAPE '\\'){captured_search})"
            )
            params.append("%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%")
            idx += 1

        if boundary is not None:
            if boundary[0] is None:
                # DESC NULLS FIRST: finish undated ID ties, then dated rows.
                conditions.append(
                    f"((c.created_at IS NULL AND c.id < ${idx}) OR c.created_at IS NOT NULL)"
                )
                params.append(boundary[1])
                idx += 1
            else:
                conditions.append(f"(c.created_at, c.id) < (${idx}, ${idx + 1})")
                params.extend(boundary)
                idx += 2

        where = " AND ".join(conditions)
        order_by = (
            "ORDER BY c.updated_at DESC NULLS LAST, c.id DESC" if changed_since is not None
            else "ORDER BY c.created_at DESC NULLS FIRST, c.id DESC"
        )

        window = f"LIMIT ${idx}" if cursor_mode else f"LIMIT ${idx} OFFSET ${idx + 1}"
        window_params = [page_size + 1] if cursor_mode else [page_size, offset]
        async with acquire_connection(db_client.pool) as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL app.bypass_rls = 'true'")
                rows = await conn.fetch(
                    f"""
                    SELECT c.id, c.talklee_call_id, c.created_at, c.phone_number,
                           c.status, c.duration_seconds, c.outcome, c.campaign_id,
                           c.summary, c.transcript_save_state, c.transcript_json,
                           to_jsonb(c)->'summary_json'->>'outcome' AS lead_outcome,
                           c.direction, c.caller_ani, c.caller_ani_private,
                           c.called_did, c.assignment_id, c.route_version,
                           c.config_version, c.route_snapshot,
                           c.admission_status, c.admission_reason,
                           c.consent_status, c.processing_status, c.billing_status,
                           c.billing_hold_reason,
                           camp.name AS campaign_name,
                           ld.best_time_to_call AS best_time_to_call,
                           (SELECT leg.from_number FROM call_legs leg
                             WHERE leg.call_id = c.id
                               AND leg.direction = 'outbound'
                               AND NULLIF(BTRIM(leg.from_number), '') IS NOT NULL
                             ORDER BY leg.created_at, leg.id LIMIT 1)
                               AS outbound_from_number,
                           (SELECT r.id FROM recordings_s3 r
                             WHERE r.call_id = c.id AND r.tenant_id = c.tenant_id
                               AND r.status = 'uploaded'
                             ORDER BY r.created_at DESC LIMIT 1) AS recording_id,
                           (SELECT r.status FROM recordings_s3 r
                             WHERE r.call_id = c.id AND r.tenant_id = c.tenant_id
                             ORDER BY r.created_at DESC LIMIT 1) AS recording_status,
                           (SELECT r.notice_state FROM recordings_s3 r
                             WHERE r.call_id = c.id AND r.tenant_id = c.tenant_id
                               AND r.status = 'uploaded'
                             ORDER BY r.created_at DESC LIMIT 1) AS recording_notice,
                           (SELECT r.transfer_part FROM recordings_s3 r
                             WHERE r.call_id = c.id AND r.tenant_id = c.tenant_id
                               AND r.status = 'uploaded'
                             ORDER BY r.created_at DESC LIMIT 1) AS recording_transfer_part,
                           ((c.transcript IS NOT NULL AND BTRIM(c.transcript) <> '')
                             OR EXISTS (SELECT 1 FROM transcripts tr
                                         WHERE tr.call_id = c.id
                                           AND (tr.tenant_id = c.tenant_id OR tr.tenant_id IS NULL)
                                           AND COALESCE(tr.full_text, '') <> ''))
                               AS has_transcript,
                           EXISTS (SELECT 1 FROM call_feedback f
                                    WHERE f.call_id = c.id AND f.tenant_id = c.tenant_id) AS has_feedback,
                           {_captured_contact_rows_sql()} AS captured_contact_rows
                    FROM calls c
                    LEFT JOIN campaigns camp ON camp.id = c.campaign_id AND camp.tenant_id = c.tenant_id
                    LEFT JOIN leads ld ON ld.id = c.lead_id AND ld.tenant_id = c.tenant_id
                    WHERE {where}
                    {order_by}
                    {window}
                    """,
                    *params,
                    *window_params,
                )
                total = None if cursor_mode else await conn.fetchval(
                    f"SELECT COUNT(*) FROM calls c WHERE {where}",
                    *params,
                )

        next_cursor = None
        if cursor_mode and len(rows) > page_size:
            rows = rows[:page_size]
            next_cursor = encode_history_cursor(rows[-1]["id"], rows[-1]["created_at"], scope)
        items = []
        for row in rows:
            contacts = _display_captured_contacts(row)
            created_at = row["created_at"]
            snapshot, checksum, route_id = _route_metadata(row)
            row_direction = row["direction"] or "outbound"
            inbound_from = _display_caller_ani(row)
            display_from = _display_from_number(row)
            display_to = (
                row["called_did"] if row_direction == "inbound" else row["phone_number"]
            ) or ""
            items.append(
                CallListItem(
                    id=str(row["id"]),
                    talklee_call_id=row["talklee_call_id"],
                    timestamp=(
                        created_at.isoformat()
                        if hasattr(created_at, "isoformat")
                        else str(created_at)
                    ),
                    from_number=display_from,
                    to_number=display_to,
                    status=row["status"] or "unknown",
                    duration_seconds=row["duration_seconds"],
                    outcome=row["outcome"],
                    campaign_name=row["campaign_name"],
                    campaign_id=str(row["campaign_id"]) if row["campaign_id"] else None,
                    summary=row["summary"],
                    recording_id=(
                        str(row["recording_id"]) if row["recording_id"] is not None else None
                    ),
                    lead_outcome=row["lead_outcome"],
                    captured_phone=contacts["captured_phone"],
                    captured_email=contacts["captured_email"],
                    captured_phone_confirmed=contacts["captured_phone_confirmed"],
                    captured_email_confirmed=contacts["captured_email_confirmed"],
                    has_feedback=bool(row["has_feedback"]),
                    direction=row_direction,
                    caller_ani=inbound_from,
                    called_did=row["called_did"],
                    inbound_campaign_id=(_inbound_config_id(row)),
                    assignment_id=str(row["assignment_id"]) if row["assignment_id"] else None,
                    route_id=route_id,
                    route_version=row["route_version"],
                    config_version=row["config_version"],
                    config_checksum=checksum,
                    admission_status=row["admission_status"],
                    admission_reason=row["admission_reason"],
                    consent_status=row["consent_status"],
                    processing_status=row["processing_status"],
                    billing_status=row["billing_status"],
                    billing_hold_reason=row["billing_hold_reason"],
                    recording_status=_recording_state(row, snapshot),
                    recording_notice=row.get("recording_notice"),
                    recording_transfer_part=row.get("recording_transfer_part"),
                    transcript_status=_transcript_state(row),
                    transcript_save_state=row.get("transcript_save_state") or "unknown",
                    media_state=_media_state(row),
                    best_time_to_call=row.get("best_time_to_call"),
                )
            )

        return CallListResponse(
            items=items,
            page=page,
            page_size=page_size,
            total=None if cursor_mode else total or 0,
            next_cursor=next_cursor,
            tenant_id=str(current_user.tenant_id),
            user_id=str(current_user.id),
        )

    except DatabasePoolTimeoutError:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch calls: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch calls")


class CallRedialPreview(BaseModel):
    eligible: bool
    reason: Optional[str] = None
    reason_code: Optional[str] = None
    caller_id: Optional[str] = None
    trunk_id: Optional[str] = None
    campaign_id: str
    lead_id: str
    phone_number: str
    job_id: str


class CallRedialReceipt(BaseModel):
    status: str
    job_id: str
    campaign_id: str
    lead_id: str
    phone_number: str
    message: str


@router.get(
    "/{call_id}/redial", response_model=CallRedialPreview,
    dependencies=[Depends(_require_calls_read), Depends(require_permission(Permission.CALLS_CREATE))],
)
async def get_call_redial(
    call_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Read current single-contact eligibility without scheduling a call."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="No tenant context")
    try:
        return await preview_redial(db_client.pool, tenant_id=str(current_user.tenant_id), call_id=str(call_id))
    except RedialError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    except Exception as exc:
        logger.warning("redial_readiness_unavailable call=%s error=%s", call_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail={"code": "redial_readiness_unavailable", "message": "Call readiness could not be checked. Please try again."}) from exc


@router.post(
    "/{call_id}/redial", response_model=CallRedialReceipt, status_code=202,
    dependencies=[Depends(_require_calls_read), Depends(require_permission(Permission.CALLS_CREATE)), Depends(rate_limit_dependency)],
)
async def redial_call(
    call_id: UUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Request one durable redial; repeating the request reuses its job."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="No tenant context")
    try:
        from app.core.container import get_container

        return await request_redial(
            db_client.pool, get_container().queue_service,
            tenant_id=str(current_user.tenant_id), call_id=str(call_id),
            user_id=str(current_user.id),
        )
    except RedialError as exc:
        raise HTTPException(status_code=exc.status_code, detail={"code": exc.code, "message": exc.message}) from exc
    except Exception as exc:
        logger.warning("redial_request_unavailable call=%s error=%s", call_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail={"code": "redial_request_unavailable", "message": "Redial could not be confirmed. Retry this same call to check the existing request."}) from exc


@router.get(
    "/{call_id}",
    response_model=CallDetail,
    dependencies=[Depends(_require_calls_read)],
)
async def get_call(
    call_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """
    Get individual call details.

    Used by: Call detail modal/page.

    Returns full call information including transcript and recording reference.
    """
    try:
        if not current_user.tenant_id:
            raise HTTPException(status_code=403, detail="No tenant context")
        try:
            call_uuid = UUID(call_id)
            tenant_uuid = UUID(str(current_user.tenant_id))
        except (TypeError, ValueError, AttributeError):
            raise HTTPException(status_code=404, detail="Call not found")

        async with acquire_connection(db_client.pool) as conn:
            async with conn.transaction():
                await conn.execute("SET LOCAL app.bypass_rls = 'true'")
                call_row = await conn.fetchrow(
                    f"""
                    SELECT c.*,
                           camp.name AS campaign_name,
                           ld.best_time_to_call AS best_time_to_call,
                           {_captured_contact_rows_sql()} AS captured_contact_rows,
                           (SELECT tr.full_text FROM transcripts tr
                             WHERE tr.call_id=c.id
                               AND (tr.tenant_id=c.tenant_id OR tr.tenant_id IS NULL)
                             ORDER BY tr.created_at DESC LIMIT 1)
                               AS persisted_transcript,
                           EXISTS (SELECT 1 FROM transcripts tr
                                    WHERE tr.call_id=c.id
                                      AND (tr.tenant_id=c.tenant_id OR tr.tenant_id IS NULL)
                                      AND COALESCE(tr.full_text, '') <> '')
                               AS has_transcript,
                           (SELECT r.id FROM recordings_s3 r
                             WHERE r.call_id=c.id AND r.tenant_id=c.tenant_id
                             ORDER BY r.created_at DESC LIMIT 1)
                               AS recording_id,
                           (SELECT r.status FROM recordings_s3 r
                             WHERE r.call_id=c.id AND r.tenant_id=c.tenant_id
                             ORDER BY r.created_at DESC LIMIT 1)
                               AS recording_status,
                           (SELECT r.notice_state FROM recordings_s3 r
                             WHERE r.call_id=c.id AND r.tenant_id=c.tenant_id
                               AND r.status = 'uploaded'
                             ORDER BY r.created_at DESC LIMIT 1)
                               AS recording_notice,
                           (SELECT r.transfer_part FROM recordings_s3 r
                             WHERE r.call_id=c.id AND r.tenant_id=c.tenant_id
                               AND r.status = 'uploaded'
                             ORDER BY r.created_at DESC LIMIT 1)
                               AS recording_transfer_part,
                           (SELECT NULLIF(u.policy_snapshot->>'actual_seconds', '')::int
                             FROM inbound_usage_transactions u
                             WHERE u.call_id=c.id AND u.tenant_id=c.tenant_id
                               AND u.call_leg_id IS NULL
                               AND u.transaction_type IN ('finalize','release','reverse')
                             ORDER BY u.created_at DESC LIMIT 1)
                               AS billed_duration_seconds,
                           (SELECT leg.from_number FROM call_legs leg
                             WHERE leg.call_id = c.id
                               AND leg.direction = 'outbound'
                               AND NULLIF(BTRIM(leg.from_number), '') IS NOT NULL
                             ORDER BY leg.created_at, leg.id LIMIT 1)
                               AS outbound_from_number,
                           to_jsonb(c)->'summary_json' AS persisted_summary_json
                    FROM calls c
                    LEFT JOIN campaigns camp ON camp.id=c.campaign_id AND camp.tenant_id=c.tenant_id
                    LEFT JOIN leads ld ON ld.id = c.lead_id AND ld.tenant_id = c.tenant_id
                    WHERE c.id=$1 AND c.tenant_id=$2
                    """,
                    call_uuid,
                    tenant_uuid,
                )
                if not call_row:
                    raise HTTPException(status_code=404, detail="Call not found")
                leg_rows = await conn.fetch(
                    """
                    SELECT id, leg_type, direction, provider, provider_leg_id,
                           from_number, to_number, status, started_at,
                           answered_at, ended_at, duration_seconds, metadata
                    FROM call_legs
                    WHERE call_id=$1 AND leg_type ILIKE '%transfer%'
                    ORDER BY created_at
                    """,
                    call_uuid,
                )

        call = dict(call_row)
        contacts = _display_captured_contacts(call)
        recording_id = call.get("recording_id")

        # Normalize summary_json: asyncpg may return JSONB as str or dict
        raw_summary_json = call.get("persisted_summary_json") or call.get("summary_json")
        if isinstance(raw_summary_json, str):
            try:
                summary_json = json.loads(raw_summary_json)
            except (json.JSONDecodeError, ValueError):
                summary_json = None
        elif isinstance(raw_summary_json, dict):
            summary_json = raw_summary_json
        else:
            summary_json = None

        snapshot, checksum, route_id = _route_metadata(call)
        direction = call.get("direction") or "outbound"
        inbound_from = _display_caller_ani(call)
        display_from = _display_from_number(call)
        display_to = (
            call.get("called_did") if direction == "inbound" else call.get("phone_number")
        ) or ""
        transfer_legs = []
        for leg in leg_rows:
            item = dict(leg)
            for key in ("id",):
                if item.get(key) is not None:
                    item[key] = str(item[key])
            for key in ("started_at", "answered_at", "ended_at"):
                if item.get(key) is not None and hasattr(item[key], "isoformat"):
                    item[key] = item[key].isoformat()
            item["metadata"] = _json_object(item.get("metadata"))
            transfer_legs.append(item)

        created_at = call.get("created_at", "")
        return CallDetail(
            **caller_identity_projection(call),
            id=str(call["id"]),
            talklee_call_id=call.get("talklee_call_id"),
            timestamp=(
                created_at.isoformat() if hasattr(created_at, "isoformat") else str(created_at)
            ),
            from_number=display_from,
            to_number=display_to,
            status=call.get("status", "unknown"),
            duration_seconds=call.get("duration_seconds"),
            outcome=call.get("outcome"),
            transcript=call.get("transcript") or call.get("persisted_transcript"),
            recording_id=str(recording_id) if recording_id is not None else None,
            campaign_id=str(call["campaign_id"]) if call.get("campaign_id") else None,
            lead_id=str(call["lead_id"]) if call.get("lead_id") else None,
            summary=call.get("summary"),
            summary_json=summary_json,
            campaign_name=call.get("campaign_name"),
            captured_phone=contacts["captured_phone"],
            captured_email=contacts["captured_email"],
            captured_phone_confirmed=contacts["captured_phone_confirmed"],
            captured_email_confirmed=contacts["captured_email_confirmed"],
            direction=direction,
            provider=call.get("provider"),
            provider_call_id=call.get("provider_call_id"),
            caller_ani=inbound_from,
            called_did=call.get("called_did"),
            inbound_campaign_id=(_inbound_config_id(call)),
            assignment_id=str(call["assignment_id"]) if call.get("assignment_id") else None,
            route_id=route_id,
            route_version=call.get("route_version"),
            config_version=call.get("config_version"),
            config_checksum=checksum,
            ingress=call.get("ingress"),
            route_snapshot=snapshot if direction == "inbound" else None,
            admission_status=call.get("admission_status"),
            admission_reason=call.get("admission_reason"),
            consent_status=call.get("consent_status"),
            processing_status=call.get("processing_status"),
            billing_status=call.get("billing_status"),
            billing_hold_reason=call.get("billing_hold_reason"),
            reserved_seconds=call.get("reserved_seconds"),
            recording_status=_recording_state(call, snapshot),
            recording_notice=call.get("recording_notice"),
            recording_transfer_part=call.get("recording_transfer_part"),
            transcript_status=_transcript_state(call),
            transcript_save_state=call.get("transcript_save_state") or "unknown",
            media_state=_media_state(call),
            answer_delay_seconds=(
                _duration_between(call.get("started_at"), call.get("answered_at"))
                if call.get("answered_at")
                else None
            ),
            conversation_duration_seconds=(
                _duration_between(call.get("answered_at"), call.get("ended_at"))
                if call.get("answered_at")
                else None
            ),
            billed_duration_seconds=call.get("billed_duration_seconds"),
            cost=float(call["cost"]) if call.get("cost") is not None else None,
            transfer_legs=transfer_legs,
            best_time_to_call=call.get("best_time_to_call"),
        )

    except (HTTPException, DatabasePoolTimeoutError):
        raise
    except Exception as e:
        logger.error(f"Failed to fetch call {call_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch call")


@router.get(
    "/{call_id}/transcript",
    dependencies=[Depends(_require_calls_read)],
)
async def get_call_transcript(
    call_id: ResourceUUID,
    format: str = Query("json", description="Format: 'json' or 'text'"),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """
    Get call transcript in requested format (Day 10).

    Used by: Transcript viewer in call details.

    Query params:
        - format: 'json' for structured turns, 'text' for plain text

    Returns:
        JSON format: {"turns": [...], "metadata": {...}}
        Text format: Plain text transcript
    """
    require_workspace(current_user)
    try:
        async with acquire_with_tenant(db_client.pool, str(current_user.tenant_id)) as conn:
            # The current owned calls snapshot wins over historical child rows.
            call = await conn.fetchrow(
                "SELECT transcript,transcript_json,transcript_save_state,updated_at "
                "FROM calls WHERE id=$1::uuid AND tenant_id=$2::uuid",
                call_id, str(current_user.tenant_id),
            )
            if call is None:
                raise HTTPException(status_code=404, detail="Call not found")
            raw = call["transcript_json"]
            if isinstance(raw, str):
                raw = json.loads(raw)
            turns = raw if isinstance(raw, (list, dict)) else []
            text = call["transcript"] or ""
            saved_at = call["updated_at"]
            # Only legacy rows with no current snapshot may use a child. Pick
            # deterministically and pin tenant on the child too.
            if not text and (raw is None or (raw == [] and call["transcript_save_state"] == "unknown")):
                child = await conn.fetchrow(
                    "SELECT turns,full_text,updated_at FROM transcripts "
                    "WHERE call_id=$1::uuid AND tenant_id=$2::uuid "
                    "ORDER BY updated_at DESC,id DESC LIMIT 1",
                    call_id, str(current_user.tenant_id),
                )
                if child:
                    raw = child["turns"]
                    turns = json.loads(raw) if isinstance(raw, str) else (raw or [])
                    text = child["full_text"] or ""
                    saved_at = child["updated_at"]
        canonical = conversation_turns(turns)
        if turns:
            text = transcript_text_from_turns(turns)
        state = call["transcript_save_state"]
        if format == "text":
            return {"format": "text", "transcript": text, "call_id": call_id,
                    "transcript_save_state": state}
        visible = [t for t in canonical if t.get("include_in_plaintext", True) and t.get("content")]
        return {"format": "json", "turns": canonical, "call_id": call_id,
                "transcript_save_state": state,
                "metadata": {"word_count": sum(len(t["content"].split()) for t in visible),
                             "turn_count": len(visible), "created_at": saved_at,
                             "transcript_save_state": state}}
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Failed to fetch transcript error_type=%s", type(exc).__name__)
        raise HTTPException(status_code=500, detail="Failed to fetch transcript") from exc


@router.get(
    "/{call_id}/summary",
    dependencies=[Depends(_require_calls_read)],
)
async def get_call_summary(
    call_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Process saved evidence and return a revision-bound summary observation.

    Partial transcripts remain reviewable without claiming that missing words
    were recovered. A superseded or unsaved summary is unavailable.
    """
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="Tenant ID required")
    from app.domain.services.call_summary.store import generate_and_store, summary_response

    try:
        summary = await generate_and_store(db_client.pool, str(current_user.tenant_id), call_id)
        return await summary_response(db_client.pool, str(current_user.tenant_id), call_id, summary)
    except Exception:
        logger.error("get_call_summary failed call=%s", call_id[:12], exc_info=True)
        raise HTTPException(status_code=500, detail="Could not generate summary")


# =============================================================================
# Day 1: Call Events & Legs Endpoints
# =============================================================================


@router.get(
    "/{call_id}/events",
    dependencies=[Depends(_require_calls_read)],
)
async def get_call_events(
    call_id: ResourceUUID,
    limit: int = Query(100, ge=1, le=200),
    event_type: Optional[str] = Query(None, description="Filter by event type"),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """
    Get call events (timeline) for a specific call.

    Returns chronological list of events: state changes, leg starts,
    transcripts, LLM calls, TTS, webhooks, etc.

    Query params:
        - limit: Max events to return (default 100, max 200)
        - event_type: Filter by type (state_change, transcript, etc.)
    """
    require_workspace(current_user)
    try:
        # Verify call belongs to tenant
        if not verify_tenant_access(db_client, "calls", call_id, current_user.tenant_id):
            raise HTTPException(status_code=404, detail="Call not found")

        # Build query
        query = db_client.table("call_events").select("*").eq("call_id", call_id)

        if event_type:
            query = query.eq("event_type", event_type)

        response = query.order("created_at", desc=False).limit(limit).execute()

        return {
            "call_id": call_id,
            "events": response.data or [],
            "count": len(response.data) if response.data else 0,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch events for call {call_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch call events")


@router.get(
    "/{call_id}/legs",
    dependencies=[Depends(_require_calls_read)],
)
async def get_call_legs(
    call_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """
    Get call legs for a specific call.

    Returns all legs (PSTN, WebSocket, SIP, etc.) with their status
    and timing information.
    """
    require_workspace(current_user)
    try:
        # Verify call belongs to tenant
        if not verify_tenant_access(db_client, "calls", call_id, current_user.tenant_id):
            raise HTTPException(status_code=404, detail="Call not found")

        response = (
            db_client.table("call_legs")
            .select("*")
            .eq("call_id", call_id)
            .order("created_at", desc=False)
            .execute()
        )

        return {
            "call_id": call_id,
            "legs": response.data or [],
            "count": len(response.data) if response.data else 0,
        }

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Failed to fetch legs for call {call_id}: {e}", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to fetch call legs")
