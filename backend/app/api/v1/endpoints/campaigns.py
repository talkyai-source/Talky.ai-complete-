"""
Campaigns API with Dialer Engine Integration
Handles campaign CRUD, contact management, and job enqueueing for the dialer

Day 9 Additions:
- POST /campaigns/{id}/contacts - Add single contact to campaign
- GET /campaigns/{id}/contacts - List contacts for a campaign with pagination

Refactored: Business logic delegates to CampaignService.
"""
from app.core.error_handlers import safe_exception_message
from app.api.v1.validation import ResourceUUID, pagination_offset
import logging
import os
import uuid
from collections import OrderedDict
from copy import deepcopy
from time import monotonic as _stats_now
from datetime import datetime, timedelta, timezone
from typing import Any, List, Optional

from fastapi import APIRouter, HTTPException, Request, Depends, Query
from fastapi.encoders import jsonable_encoder
from app.core.db_utils import acquire_with_tenant
from app.core.db import DATABASE_RETRYABLE_ERRORS
from app.core.postgres_adapter import Client
from app.core.dotenv_compat import load_dotenv

from app.domain.models.dialer_job import DialerJob, JobStatus
from app.domain.services.queue_service import DialerQueueService
from app.domain.services.campaign_service import (
    CampaignDirectionError,
    CampaignDispatchError,
    CampaignError,
    CampaignNotFoundError,
    CampaignPermissionCheckUnavailable,
    CampaignReadinessError,
    CampaignService,
    CampaignStateError,
)
from app.domain.services.phone_number_normalizer import (
    normalize_phone_number,
    phone_number_error,
)
from app.domain.services.event_emitter import emit_event_via_pool
from app.domain.services.audit_logger import AuditLogger
from app.domain.services.telephony.call_authority import read_call_authority
from app.domain.services.appsumo.messages import limit_code
from app.services.campaign_duplication import CampaignDuplicationRefused, duplicate_campaign_snapshot
from app.api.v1.dependencies import (
    get_db_client,
    get_db_read_client,
    get_current_user,
    get_audit_logger,
    CurrentUser,
)
from app.api.v1.schemas.campaigns import (
    ApplyTtsConfigRequest,
    CallingRulesResponse,
    CampaignCreateRequest,
    CampaignPromptPreviewRequest,
    CampaignPromptPreviewResponse,
    CampaignStartRequest,
    CampaignUpdateRequest,
    ContactCreate,
    ContactUpdate,
    ContactListResponse,
)
from app.api.v1.endpoints._outbound_campaign import require_owned_outbound_campaign
from app.api.v1.endpoints._contact_phone_edit import (
    DNC_MARK_TAKEN,
    release_called_contact,
    reset_invalid_number_skip,
)

load_dotenv()

# Aggregate snapshots only; authorization, campaign status and the live dialer
# blocking reason are read on every request. Keep this per-process cache small.
_campaign_stats_cache = OrderedDict()
_CAMPAIGN_STATS_TTL = 10.0
_CAMPAIGN_STATS_MAX = 128


async def _count_new_contact_if_running(
    db_client, campaign: dict, campaign_id: str, tenant_id: str, do_not_call: bool = False,
) -> None:
    """A brand-new contact on a running campaign counts once in ``total_leads``.

    The add endpoint never touched that column, so the campaign list and detail
    showed the old total. One atomic, tenant-scoped, status-guarded increment;
    best effort. Completed/failed counters are never touched.
    """
    if str(campaign.get("status") or "") != "running" or do_not_call:
        # A do-not-call contact can never be selected, so it never counts toward 100%.
        return
    try:
        async with acquire_with_tenant(db_client.pool, str(tenant_id)) as conn:
            await conn.execute(
                "UPDATE campaigns SET total_leads = COALESCE(total_leads, 0) + 1"
                " WHERE id = $1::uuid AND tenant_id = $2::uuid AND status = 'running'"
                " AND direction = 'outbound'",
                str(campaign_id), str(tenant_id))
    except Exception as exc:  # noqa: BLE001 - the contact write stands
        logger.warning("contact_total_not_counted campaign=%s error=%s",
                       str(campaign_id)[:8], type(exc).__name__)


async def _contact_has_live_call(db_client, tenant_id: str, lead_id: str) -> bool:
    """True when a real (non-test) call of this contact is live. Raises on a failed read."""
    from app.api.v1.endpoints.telephony_bridge import CAMPAIGN_LIVE_CALL_STATUSES
    async with acquire_with_tenant(db_client.pool, str(tenant_id)) as conn:
        # A plain SELECT ... LIMIT 1 (not SELECT EXISTS(...)): the tenant-SQL scanner reads the
        # tenant predicate of a top-level WHERE, not of a sub-select.
        return await conn.fetchval(
            "SELECT 1 FROM calls WHERE tenant_id = $1::uuid AND lead_id = $2::uuid"
            " AND status = ANY($3::text[]) AND is_test IS NOT TRUE LIMIT 1",
            str(tenant_id), str(lead_id), list(CAMPAIGN_LIVE_CALL_STATUSES)) is not None


async def _queue_new_contacts_if_running(
    db_client, campaign: dict, campaign_id: str, tenant_id: str, lead_id: str,
) -> None:
    """The contact just written gets its dialer job now while the campaign runs (G-F8).

    Reuses the Start path (``allow_running=True``) narrowed to this one lead
    (``only_lead_ids``), so no other pending contact is ever queued by it: the dedupe over active
    jobs and ``uq_dialer_jobs_one_active_per_lead`` keep a lead from getting two
    jobs, and the dialler still applies the calling-hours and do-not-call checks
    before every dial. Best effort: the contact write stands whatever happens here.
    A lost race on the job insert (two contacts added at once) is retried once.
    """
    if str(campaign.get("status") or "") != "running":
        return
    # The start path only sees active JOBS. A contact removed during its live call and
    # added back, or renumbered while its first call is still up, has no active job yet
    # a live call: queueing it would ring the same person twice. Unreadable counts as
    # live. The contact then waits for the next Start, as before.
    try:
        live = await _contact_has_live_call(db_client, tenant_id, lead_id)
    except Exception:  # noqa: BLE001 - never queue on an unknown
        live = True
    if live:
        logger.warning("contact_queue_skipped_live_call campaign=%s", str(campaign_id)[:8])
        return
    for attempt in (1, 2):
        try:
            await _get_campaign_service(db_client).start_campaign(
                campaign_id=str(campaign_id), tenant_id=str(tenant_id), allow_running=True,
                only_lead_ids=[str(lead_id)])
            return
        except CampaignDispatchError as exc:
            if attempt == 2:
                logger.warning("contact_queue_failed campaign=%s error=%s",
                               str(campaign_id)[:8], type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - the contact write stands
            logger.warning("contact_queue_failed campaign=%s error=%s",
                           str(campaign_id)[:8], type(exc).__name__)
            return


def _require_contact_write(response, campaign_id: str, operation: str) -> dict:
    """Reject adapter errors/zero rows instead of fabricating API success."""
    error = str(getattr(response, "error", "") or "")
    if "leads_outbound_campaign_guard" in error:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inbound_campaign_managed_separately",
                "message": (
                    "The campaign changed to inbound before the contact write "
                    "completed. Use the inbound campaign lifecycle."
                ),
                "campaign_ids": [str(campaign_id)],
            },
        )
    if error:
        raise HTTPException(
            status_code=500,
            detail=f"Failed to {operation} contact",
        )
    data = getattr(response, "data", None)
    if not data:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "contact_write_conflict",
                "message": "The contact changed before the write completed. Reload and retry.",
            },
        )
    return data[0]

logger = logging.getLogger(__name__)


def _get_campaign_service(db_client: Client) -> CampaignService:
    """Build CampaignService using the DI container's queue service."""
    from app.core.container import get_container
    container = get_container()
    queue_service = container.queue_service if container.is_initialized else None
    return CampaignService(db_client, queue_service=queue_service)

from app.core.security.api_security import rate_limit_dependency
from app.core.security.rbac import require_permission, Permission
from app.core.security.idempotency import (
    idempotency_dependency, 
    store_idempotent_response, 
    release_idempotency_lock
)
from app.api.v1.workspace_required import require_workspace
import json

router = APIRouter(prefix="/campaigns", tags=["campaigns"])


def _reject_inbound_campaign_mutation(
    db_client: Client,
    campaign_ids: list[str],
    *,
    tenant_id: Optional[str],
) -> None:
    """Keep the legacy outbound API from bypassing inbound version/audit rules."""

    if not campaign_ids:
        return
    try:
        query = (
            db_client.table("campaigns")
            .select("id, direction")
            .in_("id", [str(value) for value in campaign_ids])
        )
        if tenant_id:
            query = query.eq("tenant_id", tenant_id)
        response = query.execute()
        if getattr(response, "error", None):
            raise RuntimeError(response.error)
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("campaign direction guard unavailable: %s", exc)
        raise HTTPException(
            status_code=503,
            detail="Campaign direction check unavailable",
        ) from exc
    inbound_ids = [
        str(row.get("id"))
        for row in (response.data or [])
        if str(row.get("direction") or "outbound").lower() == "inbound"
    ]
    if inbound_ids:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inbound_campaign_managed_separately",
                "message": (
                    "Inbound campaigns must be changed through the inbound "
                    "campaign versioned lifecycle."
                ),
                "campaign_ids": inbound_ids,
            },
        )


_ACCOUNT_CANNOT_CALL_MESSAGES = {
    "tenant_suspended": (
        "This account is suspended, so campaigns cannot start. "
        "Billing and Support stay available."
    ),
    "tenant_cancelled": "This account is closed, so campaigns cannot start.",
}


async def _require_account_can_call(db_client: Client, tenant_id: str) -> None:
    """Refuse a start the call guard would refuse call by call (D4-7).

    Same authority every call path reads (subscription status, formal holds,
    the formal parent), read the same way the call guard reads it: the parent
    and hold rows belong to other tenants, so the read is service-scoped with
    the explicit tenant predicate inside ``read_call_authority``.
    """
    try:
        async with acquire_with_tenant(db_client.pool, None) as conn:
            authority = await read_call_authority(conn, tenant_id)
    except Exception as exc:
        logger.warning("campaign_start_authority_unavailable tenant=%s error=%s", tenant_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail={
            "code": "account_status_unavailable",
            "message": "Account status could not be checked. Retry shortly.",
        }) from exc
    if not authority.allowed:
        raise HTTPException(status_code=403, detail={
            "code": "tenant_suspended",
            "reason": authority.reason,
            "message": _ACCOUNT_CANNOT_CALL_MESSAGES.get(
                authority.reason,
                "This account is on hold, so campaigns cannot start. Contact support.",
            ),
        })


def _update_owned_outbound_campaign(
    db_client: Client,
    *,
    campaign_id: str,
    tenant_id: str,
    payload: dict[str, Any],
    operation: str,
    expected_updated_at=None,
) -> dict[str, Any]:
    """Compare-and-set one legacy campaign mutation at its final write.

    The earlier direction read exists for a useful error, but it is not a
    lock. An inbound conversion that commits while validation/provider calls
    are in flight must win; matching direction and tenant on the UPDATE makes
    that decision atomic and prevents downstream outbound side effects.
    """

    query = (
        db_client.table("campaigns")
        .update(payload)
        .eq("id", campaign_id)
        .eq("tenant_id", tenant_id)
        .eq("direction", "outbound")
    )
    if expected_updated_at is not None:
        query = query.eq("updated_at", expected_updated_at)
    response = query.execute()
    error = getattr(response, "error", None)
    if error:
        logger.error("Failed to %s %s: %s", operation, campaign_id, error)
        raise HTTPException(
            status_code=500,
            detail=f"Failed to {operation}",
        )
    data = getattr(response, "data", None)
    if not data:
        # Classify the compare-and-set miss inside the authenticated tenant.
        # Missing and foreign IDs deliberately share the same 404 response;
        # only a tenant-owned inbound row earns the lifecycle-specific 409.
        probe = (
            db_client.table("campaigns")
            .select("*" if expected_updated_at is not None else "id, direction")
            .eq("id", campaign_id)
            .eq("tenant_id", tenant_id)
            .execute()
        )
        probe_error = getattr(probe, "error", None)
        if probe_error:
            logger.error(
                "Failed to classify zero-row %s for %s: %s",
                operation,
                campaign_id,
                probe_error,
            )
            raise HTTPException(
                status_code=500,
                detail=f"Failed to {operation}",
            )
        owned_rows = getattr(probe, "data", None) or []
        if not owned_rows:
            raise HTTPException(status_code=404, detail="Campaign not found")
        if str(owned_rows[0].get("direction") or "outbound").lower() != "inbound":
            if expected_updated_at is not None:
                raise HTTPException(status_code=409, detail={
                    "error": "campaign_version_conflict",
                    "message": "This campaign changed since you opened it. Reload before saving.",
                    "current": jsonable_encoder(dict(owned_rows[0])),
                })
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "campaign_write_conflict",
                    "message": (
                        "The campaign changed before the write completed. "
                        "Reload it and retry."
                    ),
                    "campaign_ids": [str(campaign_id)],
                },
            )
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inbound_campaign_managed_separately",
                "message": (
                    "The campaign changed before the outbound write completed. "
                    "Reload it and use the inbound lifecycle if it was converted."
                ),
                "campaign_ids": [str(campaign_id)],
            },
        )
    return dict(data[0])


async def _apply_tts_config_atomically(
    db_client: Client,
    *,
    campaign_ids: list[str],
    tenant_id: str,
    provider: str,
    voice_id: str,
) -> list[str]:
    """Update one exact tenant-owned outbound campaign set in one transaction."""

    # Preserve request order in the response while treating equivalent UUID
    # spellings and repeated IDs as a single set member.
    try:
        requested_ids = list(
            dict.fromkeys(str(uuid.UUID(str(value))) for value in campaign_ids)
        )
    except (AttributeError, TypeError, ValueError) as exc:
        raise HTTPException(
            status_code=404,
            detail="One or more campaigns were not found",
        ) from exc
    async with acquire_with_tenant(db_client.pool, tenant_id) as conn:
        # The row locks serialize this bulk update with inbound conversion.
        rows = await conn.fetch(
            """
            SELECT id::text AS id, direction
              FROM campaigns
             WHERE tenant_id = $1::uuid
               AND id::text = ANY($2::text[])
             ORDER BY id
             FOR UPDATE
            """,
            tenant_id,
            requested_ids,
        )
        owned_by_id = {str(row["id"]): row for row in rows}
        if set(owned_by_id) != set(requested_ids):
            # Do not disclose which requested ID belongs to another tenant.
            raise HTTPException(
                status_code=404,
                detail="One or more campaigns were not found",
            )

        inbound_ids = [
            campaign_id
            for campaign_id in requested_ids
            if str(owned_by_id[campaign_id]["direction"] or "outbound").lower()
            == "inbound"
        ]
        if inbound_ids:
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "inbound_campaign_managed_separately",
                    "message": (
                        "Inbound campaigns must be changed through the inbound "
                        "campaign versioned lifecycle."
                    ),
                    "campaign_ids": inbound_ids,
                },
            )

        updated_rows = await conn.fetch(
            """
            UPDATE campaigns
               SET tts_provider = $3,
                   voice_id = $4
             WHERE tenant_id = $1::uuid
               AND id::text = ANY($2::text[])
               AND direction = 'outbound'
             RETURNING id::text AS id
            """,
            tenant_id,
            requested_ids,
            provider,
            voice_id,
        )
        updated_ids = {str(row["id"]) for row in updated_rows}
        if updated_ids != set(requested_ids):
            # This exception is raised before the transaction exits, so every
            # selected row rolls back instead of exposing a partial update.
            raise HTTPException(
                status_code=409,
                detail={
                    "error": "campaign_write_conflict",
                    "message": (
                        "The selected campaigns changed before the write completed. "
                        "Reload them and retry."
                    ),
                },
            )
    return requested_ids


def _build_validated_script_config(
    *,
    persona_type: str,
    company_name: str,
    agent_names: List[str],
    campaign_slots: dict,
    additional_instructions: str,
    knowledge_driven: bool = False,
    campaign_brief: Optional[dict[str, Any]] = None,
) -> dict[str, Any]:
    """HTTP wrapper around the domain prompt validation service."""
    from app.domain.services.campaign_prompt_service import (
        CampaignPromptValidationError,
        build_validated_script_config as _build_script_config,
    )

    try:
        return _build_script_config(
            persona_type=persona_type,
            company_name=company_name,
            agent_names=agent_names,
            campaign_slots=campaign_slots,
            additional_instructions=additional_instructions,
            knowledge_driven=knowledge_driven,
            campaign_brief=campaign_brief,
        )
    except CampaignPromptValidationError as exc:
        raise HTTPException(status_code=400, detail=safe_exception_message(exc, 'The request could not be completed.')) from exc


async def _valid_voice_ids_for_provider(provider: str, *, pool=None, tenant_id=None) -> set[str]:
    """The set of voice ids valid for a given TTS provider.

    Single source of truth for create/update/bulk-apply so a campaign's
    per-campaign voice is always validated against the provider it will
    actually run on (not just the tenant global).
    """
    from app.api.v1.endpoints.ai_options import (
        _english_google_voices,
        _get_deepgram_voices_for_current_key,
        get_elevenlabs_voices_for_current_key,
    )

    if provider == "google":
        return {v.id for v in _english_google_voices()}
    if provider == "deepgram":
        return {v.id for v in await _get_deepgram_voices_for_current_key()}
    if provider == "cartesia":
        from app.api.v1.endpoints.ai_options._catalog import _get_live_cartesia_voices
        return {v.id for v in await _get_live_cartesia_voices()}
    # default / "elevenlabs"
    from app.domain.services.voice_eligibility import VoiceEligibilityError, filter_tenant_voices
    try:
        voices = await filter_tenant_voices(pool, tenant_id, await get_elevenlabs_voices_for_current_key())
    except VoiceEligibilityError as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    return {v.id for v in voices}


@router.get("/", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ))])
async def list_campaigns(
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    # Phase 3.3 — read-only endpoint routes to the replica pool when
    # READ_DATABASE_URL is configured; falls back to the primary pool
    # otherwise (no behaviour change in single-DB deploys).
    db_client: Client = Depends(get_db_read_client),
):
    """List all campaigns belonging to the current user's tenant.

    The `get_current_user` dependency MUST be present here. Without it
    the request never establishes a tenant context, RLS treats the
    connection as anonymous, and the campaigns table returns 0 rows —
    visible to the frontend as an empty list / "no campaigns found"
    even when the tenant has many. This was the root cause of the
    'frontend shows no campaigns' bug. Defense-in-depth: also apply an
    explicit tenant filter so a future RLS misconfiguration can't leak
    other tenants' data through this endpoint.
    """
    if not current_user.tenant_id:
        # Authenticated but unattached user — return empty list rather
        # than 500 so the dashboard renders cleanly.
        return {"campaigns": []}

    try:
        from app.utils.tenant_filter import apply_tenant_filter
        query = db_client.table("campaigns").select("*")
        query = apply_tenant_filter(query, current_user.tenant_id)
        # Hide soft-deleted campaigns (see delete_campaign) so a deleted
        # campaign doesn't reappear in the list on refresh.
        query = query.neq("status", "deleted")
        query = query.order("created_at", desc=True)
        response = query.execute()
        rows = response.data
    except Exception as e:
        logger.error(f"Error listing campaigns: {e}")
        raise HTTPException(status_code=500, detail="Failed to list campaigns")

    # D5-25: the same `progress` object GET /campaigns/{id} returns, for every
    # row, from one grouped statement. Best-effort like the detail: a failed
    # read leaves `progress` null and the rows themselves unchanged.
    from app.api.v1.endpoints.telephony_bridge import CAMPAIGN_LIVE_CALL_STATUSES
    from app.domain.services.campaign_service import list_campaign_progress
    try:
        progress = await list_campaign_progress(
            db_client.pool, str(current_user.tenant_id), rows, CAMPAIGN_LIVE_CALL_STATUSES)
    except Exception as exc:
        logger.warning("campaign_list_progress_unavailable error=%s", type(exc).__name__)
        progress = {}
    return {"campaigns": [
        {**row, "progress": progress.get(str(row.get("id")))} for row in rows]}


@router.get("/calling-rules", response_model=CallingRulesResponse,
            dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ))])
async def get_calling_rules(
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_read_client),
):
    """The calling hours the server will enforce for a NEW campaign of this account (D5-29).

    ``effective_schedule`` is exactly what GET /campaigns/{id} returns for a
    campaign with no schedule of its own (same ``describe_schedule``): account
    rules, else the platform default; ``ignore_schedule_allowed`` says whether
    "call anytime" is available. ``legal_floor`` is the callee-local floor that
    no setting widens. Declared before ``/{campaign_id}`` so the path is not
    read as a campaign id.
    """
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="Current user is not associated with a tenant")
    from app.domain.services.campaign_service import describe_legal_floor
    from app.domain.services.dialer.campaign_schedule import describe_schedule
    tenant_id = str(current_user.tenant_id)
    try:
        async with acquire_with_tenant(db_client.pool, tenant_id) as conn:
            account_rules = await conn.fetchval(
                "SELECT calling_rules FROM tenants WHERE id = $1::uuid", tenant_id)
    except Exception as exc:
        logger.warning("calling_rules_unavailable error=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Calling rules are temporarily unavailable. Retry later.") from exc
    return {"effective_schedule": describe_schedule(account_rules, None, {}),
            "legal_floor": describe_legal_floor()}


@router.post(
    "/preview-prompt",
    response_model=CampaignPromptPreviewResponse,
    dependencies=[Depends(rate_limit_dependency)],
)
async def preview_prompt(
    body: CampaignPromptPreviewRequest,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_read_client),
):
    """Render the system prompt + TTS opener for a campaign draft (T4-B4).

    Read-only — never writes to the DB. Operators use this to see
    exactly what the AI will be told before starting a campaign,
    catching slot typos, missing pronunciations, and direction
    mismatches without burning a real call.

    Authentication is required (rate-limited; same dependency stack
    as the create endpoint), but no tenant filter is applied because
    the request body carries the entire campaign draft. Returns
    400 with a clear message when ``compose_prompt`` rejects the
    inputs (unknown persona, missing slot, etc.) — same error class
    the create / update flows surface.
    """
    if body.pipeline_mode == "realtime":
        from app.realtime.config import RealtimePrompt
        from app.realtime.prompts import RealtimePersona, build_realtime_instructions
        prompt = body.realtime_prompt or RealtimePrompt()
        text = build_realtime_instructions(RealtimePersona(
            agent_name=body.agent_name, company_name=body.company_name,
            goal=prompt.goal, campaign_guidance=prompt.instructions, persona_type=prompt.persona,
            opening_greeting=prompt.opening_greeting, call_direction=body.direction,
        ))
        return CampaignPromptPreviewResponse(
            system_prompt=text, greeting=prompt.opening_greeting,
            direction=body.direction, has_inbound_directive=body.direction == "inbound",
            prompt_chars=len(text), opening_mode=body.opening_mode or ("callee_first" if body.direction == "inbound" else "agent_first"),
            campaign_guidance_chars=len(prompt.instructions), campaign_guidance_budget_chars=6000,
            over_budget=False,
            layers=[{"key": "realtime", "label": "Realtime voice prompt", "content": text}],
        )
    from app.domain.services.campaign_prompt_service import (
        guidance_budget_error_message,
        guidance_budget_violation,
    )
    from app.domain.services.campaign_brief import (
        campaign_guidance_text,
        normalize_campaign_brief,
    )
    from app.domain.services.telephony_session_config import (
        build_persona_greeting,
        campaign_guidance_char_budget,
    )
    from app.services.scripts.prompts.prompt_safety import sanitize_tenant_text
    from app.services.scripts.prompts.composer import (
        PromptCompositionError,
        compose_prompt_document,
    )
    from app.services.scripts.prompts.direction import (
        INBOUND_DIRECTIVE_SENTINEL,
    )
    from app.services.scripts.prompts.inbound import TRUE_INBOUND_DIRECTIVE

    # Preview uses the exact same normalized campaign brief and the exact same
    # budget as save/start. It refuses an over-budget draft rather than showing
    # an elided prompt that could never be saved.
    guidance = sanitize_tenant_text(body.additional_instructions or "")
    try:
        brief = normalize_campaign_brief(
            body.campaign_brief.model_dump() if body.campaign_brief else None,
            company_name=body.company_name,
            agent_names=[body.agent_name],
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=safe_exception_message(exc, 'The request could not be completed.')) from exc
    violation = guidance_budget_violation(guidance, brief)
    if violation is not None:
        raise HTTPException(
            status_code=400,
            detail=guidance_budget_error_message(*violation),
        )
    opening_mode = body.opening_mode or (
        "callee_first" if body.direction == "inbound" else "agent_first"
    )
    try:
        document = compose_prompt_document(
            persona_type=body.persona_type,
            agent_name=body.agent_name,
            company_name=body.company_name,
            campaign_slots=body.campaign_slots,
            additional_instructions=guidance,
            direction=body.direction,
            opening_mode=opening_mode,
            knowledge_driven=body.knowledge_driven,
            campaign_brief=brief,
        )
    except PromptCompositionError as exc:
        raise HTTPException(status_code=400, detail=safe_exception_message(exc, 'The request could not be completed.')) from exc

    greeting = build_persona_greeting(
        persona_type=body.persona_type,
        agent_name=body.agent_name,
        company_name=body.company_name,
        direction=body.direction,
    )

    first_words = None
    if body.direction == "outbound":
        from app.domain.services.first_words_preview import outbound_first_words
        first_words = await outbound_first_words(
            getattr(db_client, "pool", None), getattr(current_user, "tenant_id", None),
            agent_name=body.agent_name, company_name=body.company_name,
            opening_mode=opening_mode,
        )

    return CampaignPromptPreviewResponse(
        system_prompt=document.system_prompt,
        greeting=greeting,
        outbound_first_words=first_words,
        direction=body.direction,
        has_inbound_directive=(
            document.system_prompt.startswith(TRUE_INBOUND_DIRECTIVE)
            or document.system_prompt.startswith(INBOUND_DIRECTIVE_SENTINEL)
        ),
        prompt_chars=len(document.system_prompt),
        opening_mode=opening_mode,
        campaign_guidance_chars=len(campaign_guidance_text(guidance, brief)),
        campaign_guidance_budget_chars=campaign_guidance_char_budget(),
        layers=[
            {"key": layer.key, "label": layer.label, "content": layer.content}
            for layer in document.layers
        ],
        over_budget=False,
    )


def _calling_config_from_schedule(schedule) -> Optional[dict]:
    """Build the ``campaigns.calling_config`` payload from a client-supplied
    calling schedule. Returns None when no schedule was sent so update never
    clobbers an existing config. Only fields the client actually set are
    written; the worker overlays them onto the tenant defaults at dial time."""
    if schedule is None:
        return None
    cfg: dict = {"ignore_schedule": bool(getattr(schedule, "ignore_schedule", False))}
    for key in ("timezone", "time_window_start", "time_window_end", "allowed_days"):
        val = getattr(schedule, key, None)
        if val not in (None, ""):
            cfg[key] = val
    return cfg


# The keys ``_calling_config_from_schedule`` can emit. An edit REPLACES these
# (an omitted key means "use the tenant default") and leaves every other
# ``calling_config`` key (trunk pin, batch_size, call_gap_seconds, ...) alone.
_SCHEDULE_CONFIG_KEYS = (
    "ignore_schedule", "timezone", "time_window_start", "time_window_end", "allowed_days",
)


def _merge_calling_config_schedule(existing, schedule_cfg: dict) -> dict:
    """Overlay the schedule keys onto the campaign's existing calling_config.

    The adapter's UPDATE is a full SET of the column, so sending only the
    schedule keys wiped the line pin, batch size and inter-call gap.
    """
    if isinstance(existing, str):
        try:
            existing = json.loads(existing)
        except ValueError:
            existing = None
    kept = {
        key: value
        for key, value in (existing if isinstance(existing, dict) else {}).items()
        if key not in _SCHEDULE_CONFIG_KEYS
    }
    kept.update(schedule_cfg)
    return kept


def _with_first_speaker(existing, first_speaker) -> dict:
    """``calling_config`` with the first-speaker choice set (D3-13); every other key kept."""
    if isinstance(existing, str):
        try:
            existing = json.loads(existing)
        except ValueError:
            existing = None
    config = dict(existing) if isinstance(existing, dict) else {}
    config["first_speaker"] = first_speaker
    return config


def _pinned_tts_provider(requested, ai_config, script_config, voice_id, *, tenant_id, campaign_ref):
    """TTS provider to store with a campaign's voice_id (aiopt-2).

    An explicit provider is kept as sent. With a voice but no provider, the
    tenant's CURRENT provider (the one the voice was just validated against) is
    frozen into the row, so a later tenant switch cannot re-pair the voice with
    another engine. Realtime campaigns carry a realtime voice, not a TTS voice,
    and an unresolvable provider keeps today's NULL (runtime heuristic applies).
    """
    if requested:
        return requested
    if not (voice_id or "").strip():
        return None
    if (script_config or {}).get("pipeline_mode") == "realtime":
        return None
    raw = getattr(ai_config, "tts_provider", None)
    resolved = str(getattr(raw, "value", raw) or "").strip().lower()
    if not resolved:
        logger.warning(
            "campaign %s tenant=%s: tenant TTS provider unresolved; storing tts_provider NULL",
            campaign_ref, tenant_id,
        )
        return None
    return resolved


@router.post("/", dependencies=[Depends(rate_limit_dependency), Depends(require_permission(Permission.CAMPAIGNS_CREATE))])
async def create_campaign(
    campaign_data: CampaignCreateRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    idempotency_key: Optional[str] = Depends(idempotency_dependency),
    db_client: Client = Depends(get_db_client)
):
    """Create a new campaign"""
    try:
        if not current_user.tenant_id:
            raise HTTPException(status_code=400, detail="Current user is not associated with a tenant")

        from app.api.v1.endpoints.ai_options import _fetch_tenant_config
        from app.domain.models.ai_config import AIProviderConfig

        selected_voice_id = campaign_data.voice_id.strip()

        # tenant_ai_configs is under FORCE RLS: a bare acquire reads zero rows
        # and silently falls back to the platform default provider below.
        async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
            ai_config = await _fetch_tenant_config(conn, current_user.tenant_id)
        if ai_config is None:
            ai_config = AIProviderConfig()

        # Per-campaign provider: validate the voice against the campaign's chosen
        # provider (NULL falls back to the tenant global).
        from app.api.v1.endpoints.campaign_voice_config import build_campaign_voice_config
        existing_script = None
        script_config, selected_voice_id = await build_campaign_voice_config(
            campaign_data, ai_config, existing=existing_script, pool=db_client.pool, tenant_id=current_user.tenant_id,
        )
        if campaign_data.agent_name_genders:
            script_config["agent_name_genders"] = campaign_data.agent_name_genders

        insert_payload = {
            "tenant_id": current_user.tenant_id,
            "name": campaign_data.name.strip(),
            "description": campaign_data.description.strip() if campaign_data.description else None,
            "system_prompt": campaign_data.system_prompt.strip(),
            "voice_id": selected_voice_id,
            "tts_provider": _pinned_tts_provider(
                campaign_data.tts_provider, ai_config, script_config, selected_voice_id,
                tenant_id=current_user.tenant_id, campaign_ref="create",
            ),
            "goal": campaign_data.goal.strip() if campaign_data.goal else None,
            "script_config": script_config,
            "direction": campaign_data.direction,
        }
        _sched = _calling_config_from_schedule(campaign_data.calling_schedule)
        if campaign_data.first_speaker is not None:
            _sched = _with_first_speaker(_sched, campaign_data.first_speaker)
        if _sched is not None:
            insert_payload["calling_config"] = _sched

        response = db_client.table("campaigns").insert(insert_payload).execute()
        if response.error:
            logger.error(f"Error creating campaign: {response.error}")
            raise HTTPException(status_code=500, detail="Failed to create campaign")
        if not response.data:
            logger.error("Campaign insert returned no rows for tenant=%s name=%s", current_user.tenant_id, insert_payload["name"])
            raise HTTPException(status_code=500, detail="Failed to create campaign")
        result = {"campaign": response.data[0]}

        # Store for idempotency (Hisham's billing layer — replays return the
        # cached response instead of double-creating). The row holds a UUID
        # and datetimes: plain json.dumps raised after the insert committed,
        # the key was released and a retry created a second campaign (QA F2-09).
        if idempotency_key:
            await store_idempotent_response(request, 200, json.dumps(jsonable_encoder(result)))

        return result
    except HTTPException:
        raise
    except Exception as e:
        if idempotency_key:
            await release_idempotency_lock(request)
        logger.error(f"Error creating campaign: {e}")
        raise HTTPException(status_code=500, detail="Failed to create campaign")


@router.post("/{campaign_id}/duplicate", status_code=201, dependencies=[
    Depends(rate_limit_dependency), Depends(require_permission(Permission.CAMPAIGNS_READ)),
    Depends(require_permission(Permission.CAMPAIGNS_CREATE)),
])
async def duplicate_campaign(
    campaign_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Persist an owned outbound draft copy, including independent knowledge."""
    if not current_user.tenant_id:
        raise HTTPException(400, "Current user is not associated with a tenant")
    try:
        copied = await duplicate_campaign_snapshot(
            db_client.pool, tenant_id=str(current_user.tenant_id), campaign_id=campaign_id,
            actor_id=str(current_user.id), actor_role=current_user.role, audit=audit_logger,
        )
    except CampaignDuplicationRefused as exc:
        raise HTTPException(exc.status_code, str(exc)) from exc
    except DATABASE_RETRYABLE_ERRORS:
        raise
    except Exception as exc:
        logger.error("campaign duplication unavailable error_type=%s", type(exc).__name__)
        if limit_code(exc):
            raise HTTPException(500, "Campaign duplication failed") from exc  # rendered as the plan-limit 409
        raise HTTPException(503, "Campaign duplication could not be confirmed. Refresh the campaign list before retrying.") from exc
    return {"campaign": copied}


@router.post("/apply-tts-config", dependencies=[Depends(rate_limit_dependency), Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def apply_tts_config(
    body: ApplyTtsConfigRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Apply a TTS provider+voice to a chosen set of the tenant's campaigns.

    Backs the AI Options 'Save → apply to these campaigns' flow. Per-campaign
    provider means unselected campaigns keep their own engine; only the listed
    ones are changed. The voice is validated against the provider once.
    """
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="Current user is not associated with a tenant")

    provider = (body.tts_provider or "").strip()
    voice_id = (body.tts_voice_id or "").strip()
    valid_voice_ids = await _valid_voice_ids_for_provider(provider, pool=db_client.pool, tenant_id=current_user.tenant_id)
    if voice_id not in valid_voice_ids:
        raise HTTPException(
            status_code=400,
            detail=f"Voice '{voice_id}' is not available for TTS provider '{provider}'.",
        )

    try:
        updated = await _apply_tts_config_atomically(
            db_client,
            campaign_ids=[str(value) for value in body.campaign_ids],
            tenant_id=current_user.tenant_id,
            provider=provider,
            voice_id=voice_id,
        )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Atomic TTS campaign update failed: %s", exc)
        raise HTTPException(
            status_code=500,
            detail="Failed to apply TTS configuration",
        ) from exc
    return {"updated": updated, "count": len(updated), "tts_provider": provider, "voice_id": voice_id}


async def _campaign_runtime(db_client: Client, tenant_id: str, campaign_id: str, campaign: dict):
    """What the campaign page shows besides the row, read on one connection.

    effective_schedule (D2-1/2/3): the calling schedule the dialer enforces.
    progress (D3-15/16): how many of the campaign's calls are still live or
    ending, counted over the stop sweep's own status set, so after a partial
    stop the number reaches 0 when the last fenced call is proved gone; and
    (D3-14) how many of its jobs a Start has not queued yet.

    Read-only and best-effort: a failed read returns (None, None) rather than
    failing the campaign page. The dialer stays the enforcement point.
    """
    from app.api.v1.endpoints.telephony_bridge import CAMPAIGN_LIVE_CALL_STATUSES
    from app.domain.services.campaign_service import campaign_progress
    from app.domain.services.dialer.campaign_schedule import describe_schedule
    try:
        async with acquire_with_tenant(db_client.pool, tenant_id) as conn:
            account_rules = await conn.fetchval(
                "SELECT calling_rules FROM tenants WHERE id = $1::uuid", tenant_id)
            zones = await conn.fetch(
                "SELECT timezone, count(*) AS contacts FROM leads"
                " WHERE tenant_id = $1::uuid AND campaign_id = $2::uuid AND status <> 'deleted'"
                " AND timezone IS NOT NULL AND btrim(timezone) <> '' GROUP BY timezone",
                tenant_id, campaign_id)
            live_calls = int(await conn.fetchval(
                "SELECT count(*) FROM calls WHERE tenant_id = $1::uuid AND campaign_id = $2::uuid"
                " AND status = ANY($3::text[]) AND is_test IS NOT TRUE",
                tenant_id, campaign_id, list(CAMPAIGN_LIVE_CALL_STATUSES)) or 0)
            # D3-14: durable jobs a Start has not queued yet.
            awaiting = int(await conn.fetchval(
                "SELECT count(*) FROM dialer_jobs WHERE tenant_id = $1::uuid AND campaign_id = $2::uuid"
                " AND status = 'pending'",
                tenant_id, campaign_id) or 0)
    except Exception as exc:
        logger.warning("campaign_runtime_unavailable campaign=%s error=%s",
                       campaign_id, type(exc).__name__)
        return None, None
    schedule = describe_schedule(account_rules, campaign.get("calling_config"),
                                 {row["timezone"]: row["contacts"] for row in zones})
    return schedule, campaign_progress(campaign.get("status"), live_calls, awaiting)


@router.get("/{campaign_id}", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ))])
async def get_campaign(
    campaign_id: ResourceUUID,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    # Phase 3.3 — read-only; routes to replica pool when configured.
    db_client: Client = Depends(get_db_read_client),
):
    """Get campaign details — delegates to CampaignService.

    `get_current_user` is required so the per-request RLS tenant context
    (`app.current_tenant_id`) is set; without it the SELECT returns zero
    rows and the edit page sees "Campaign not found".
    """
    try:
        if not current_user.tenant_id:
            raise HTTPException(
                status_code=400,
                detail="Current user is not associated with a tenant",
            )
        service = _get_campaign_service(db_client)
        campaign = await service.get_campaign(campaign_id)
        # asyncpg returns uuid columns as `uuid.UUID`, but current_user.tenant_id
        # is a string. Compare as strings so the tenant check doesn't reject
        # rows the user actually owns.
        row_tenant = campaign.get("tenant_id")
        row_tenant_str = str(row_tenant) if row_tenant is not None else None
        if current_user.tenant_id and row_tenant_str not in (None, current_user.tenant_id):
            raise CampaignNotFoundError(campaign_id)
        schedule, progress = await _campaign_runtime(
            db_client, str(current_user.tenant_id), campaign_id, campaign)
        return {"campaign": campaign, "effective_schedule": schedule, "progress": progress}
    except HTTPException:
        raise
    except CampaignNotFoundError:
        raise HTTPException(status_code=404, detail="Campaign not found")
    except Exception as e:
        logger.error(f"Error fetching campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to get campaign")


@router.put("/{campaign_id}", dependencies=[Depends(rate_limit_dependency), Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def update_campaign(
    campaign_id: ResourceUUID,
    campaign_data: CampaignUpdateRequest,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Edit a campaign without allowing prompt-composer bypass."""
    try:
        if not current_user.tenant_id:
            raise HTTPException(status_code=400, detail="Current user is not associated with a tenant")

        if campaign_data.expected_updated_at is None:
            logger.info("campaign_update_without_version tenant=%s campaign=%s",
                        current_user.tenant_id, campaign_id)

        _reject_inbound_campaign_mutation(
            db_client,
            [campaign_id],
            tenant_id=current_user.tenant_id,
        )

        # Per-campaign provider: validate the voice against the campaign's chosen
        # provider (NULL falls back to the tenant global) — same gate as create.
        from app.api.v1.endpoints.ai_options import _fetch_tenant_config
        from app.domain.models.ai_config import AIProviderConfig

        selected_voice_id = campaign_data.voice_id.strip()
        async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
            ai_config = await _fetch_tenant_config(conn, current_user.tenant_id)
        if ai_config is None:
            ai_config = AIProviderConfig()
        from app.api.v1.endpoints.campaign_voice_config import build_campaign_voice_config
        previous = db_client.table("campaigns").select("script_config, calling_config").eq("id", campaign_id).eq("tenant_id", current_user.tenant_id).execute()
        existing_script = (previous.data or [{}])[0].get("script_config") or {}
        existing_calling_config = (previous.data or [{}])[0].get("calling_config")
        if isinstance(existing_script, str):
            import json
            existing_script = json.loads(existing_script)
        script_config, selected_voice_id = await build_campaign_voice_config(
            campaign_data, ai_config, existing=existing_script, pool=db_client.pool, tenant_id=current_user.tenant_id,
        )
        if campaign_data.agent_name_genders:
            script_config["agent_name_genders"] = campaign_data.agent_name_genders

        version_time = datetime.now(timezone.utc)
        if campaign_data.expected_updated_at is not None:
            version_time = max(version_time, campaign_data.expected_updated_at + timedelta(microseconds=1))
        update_payload = {
            "name": campaign_data.name.strip(),
            "description": campaign_data.description.strip() if campaign_data.description else None,
            "system_prompt": campaign_data.system_prompt.strip(),
            "voice_id": selected_voice_id,
            "tts_provider": _pinned_tts_provider(
                campaign_data.tts_provider, ai_config, script_config, selected_voice_id,
                tenant_id=current_user.tenant_id, campaign_ref=campaign_id,
            ),
            "goal": campaign_data.goal.strip() if campaign_data.goal else None,
            "script_config": script_config,
            # Historical schema snapshots disable the timestamp trigger.
            "updated_at": version_time,
        }
        _sched = _calling_config_from_schedule(campaign_data.calling_schedule)
        if _sched is not None or campaign_data.first_speaker is not None:
            # Re-read just before the write: build_campaign_voice_config can
            # await a provider check over the network, and a line pin assigned
            # meanwhile must not be overwritten with the earlier snapshot.
            fresh = (
                db_client.table("campaigns").select("calling_config")
                .eq("id", campaign_id).eq("tenant_id", current_user.tenant_id).execute()
            )
            if fresh.data:
                existing_calling_config = fresh.data[0].get("calling_config")
            merged = (
                _merge_calling_config_schedule(existing_calling_config, _sched)
                if _sched is not None else existing_calling_config
            )
            if campaign_data.first_speaker is not None:
                merged = _with_first_speaker(merged, campaign_data.first_speaker)
            update_payload["calling_config"] = merged

        updated_campaign = _update_owned_outbound_campaign(
            db_client,
            campaign_id=campaign_id,
            tenant_id=current_user.tenant_id,
            payload=update_payload,
            operation="update campaign",
            expected_updated_at=campaign_data.expected_updated_at,
        )
        return {"campaign": updated_campaign}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to update campaign")


@router.get("/{campaign_id}/calls", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ)), Depends(require_permission(Permission.CALLS_READ))])
async def list_campaign_calls_with_transcripts(
    campaign_id: ResourceUUID,
    request: Request,
    page: int = Query(1, ge=1, le=10001),
    page_size: int = Query(20, ge=1, le=100),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Paginated list of calls for a campaign with their transcripts.

    Powers the Script Card on the campaign detail page.
    """
    pagination_offset(page, page_size)
    if not current_user.tenant_id:
        raise HTTPException(status_code=400, detail="User is not associated with a tenant")

    campaign_resp = (
        db_client.table("campaigns")
        .select("id, tenant_id")
        .eq("id", campaign_id)
        .eq("tenant_id", current_user.tenant_id)
        .limit(1)
        .execute()
    )
    if not campaign_resp.data:
        raise HTTPException(status_code=404, detail="Campaign not found")

    from app.services.scripts import fetch_campaign_transcripts
    try:
        result = await fetch_campaign_transcripts(
            pool=db_client.pool,
            tenant_id=current_user.tenant_id,
            campaign_id=campaign_id,
            page=page,
            page_size=page_size,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=safe_exception_message(exc, 'The request could not be completed.'))
    except Exception as exc:
        logger.error(f"fetch_campaign_transcripts failed campaign={campaign_id}: {exc}")
        raise HTTPException(status_code=500, detail="Failed to load campaign transcripts")
    return result


@router.get("/{campaign_id}/readiness", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ))])
async def get_campaign_readiness(
    campaign_id: uuid.UUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Current outbound telephony readiness; no state changes or carrier probes."""
    if not current_user.tenant_id:
        raise HTTPException(status_code=403, detail="No tenant context")
    try:
        return await _get_campaign_service(db_client).get_outbound_readiness(
            str(campaign_id), str(current_user.tenant_id),
        )
    except CampaignNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Campaign not found") from exc
    except CampaignDirectionError as exc:
        raise HTTPException(status_code=409, detail="Use the inbound campaign readiness controls.") from exc
    except Exception as exc:
        logger.warning("campaign_readiness_unavailable campaign=%s error=%s", campaign_id, type(exc).__name__)
        raise HTTPException(status_code=503, detail="Campaign readiness could not be checked. Retry shortly.") from exc


@router.post("/{campaign_id}/start", dependencies=[Depends(rate_limit_dependency), Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def start_campaign(
    campaign_id: ResourceUUID,
    request: Request,
    start_request: Optional[CampaignStartRequest] = None,
    current_user: CurrentUser = Depends(get_current_user),
    idempotency_key: Optional[str] = Depends(idempotency_dependency),
    db_client: Client = Depends(get_db_client)
):
    """
    Start a campaign — delegates to CampaignService.

    ``get_current_user`` is required so the per-request RLS tenant
    context (``app.current_tenant_id``) is set on the connection;
    without it the campaign-existence SELECT returns zero rows and
    the endpoint 404s even though the campaign is owned by the
    calling user. Same fix as ``get_campaign`` and the sibling
    stats / contacts / jobs endpoints.

    Validates, enqueues jobs, and updates status atomically.
    """
    try:
        if not current_user.tenant_id:
            raise HTTPException(
                status_code=400,
                detail="Current user is not associated with a tenant",
            )
        service = _get_campaign_service(db_client)

        _reject_inbound_campaign_mutation(
            db_client,
            [campaign_id],
            tenant_id=current_user.tenant_id,
        )

        # Trust the authenticated user's tenant_id over any value the
        # client ships in the body — clients shouldn't be able to start
        # someone else's campaign by spoofing tenant_id in JSON.
        tenant_id = current_user.tenant_id
        # Before any pacing write or enqueue: a suspended or held account gets
        # one clear coded refusal instead of a running campaign that dials nothing.
        await _require_account_can_call(db_client, tenant_id)
        priority_override = (start_request.priority_override if start_request else None)
        first_speaker = (start_request.first_speaker if start_request else None)

        # Activation gate: guidance saved before the budget was enforced at
        # save time (or with a larger env budget) must not go live with its
        # middle silently removed on every call. Same rule, same message as
        # save; the operator fixes the script once instead of discovering it
        # in a transcript.
        try:
            _existing_for_gate = await service.get_campaign(campaign_id)
        except Exception:  # noqa: BLE001 — the service's own start raises a clean 404 below
            _existing_for_gate = None
        if _existing_for_gate:
            from app.domain.services.campaign_prompt_service import (
                guidance_budget_error_message,
                guidance_budget_violation,
            )
            _sc = _existing_for_gate.get("script_config") or {}
            _violation = guidance_budget_violation(
                (_sc.get("additional_instructions") if isinstance(_sc, dict) else None)
                or _existing_for_gate.get("system_prompt"),
                _sc.get("campaign_brief") if isinstance(_sc, dict) else None,
            )
            if _violation is not None:
                raise HTTPException(
                    status_code=400,
                    detail=guidance_budget_error_message(*_violation),
                )

        # Persist the client's pacing choices (batch size + inter-call gap) onto
        # the campaign's calling_config so the dialer's gates read them. None →
        # leave that setting untouched. Merged (not overwritten) so schedule keys
        # already in calling_config survive.
        _batch_size = (start_request.batch_size if start_request else None)
        _call_gap = (start_request.call_gap_seconds if start_request else None)
        if _batch_size is not None or _call_gap is not None:
            try:
                _existing = await service.get_campaign(campaign_id)
                _cfg = dict(_existing.get("calling_config") or {})
                if _batch_size is not None:
                    _cfg["batch_size"] = int(_batch_size)
                if _call_gap is not None:
                    _cfg["call_gap_seconds"] = int(_call_gap)
                if not tenant_id:
                    raise HTTPException(
                        status_code=400,
                        detail="Current user is not associated with a tenant",
                    )
                _update_owned_outbound_campaign(
                    db_client,
                    campaign_id=campaign_id,
                    tenant_id=tenant_id,
                    payload={"calling_config": _cfg},
                    operation="update campaign pacing",
                )
            except HTTPException:
                raise
            except Exception as _bs_exc:
                logger.warning(
                    "failed to persist pacing config for campaign %s: %s",
                    campaign_id, _bs_exc,
                )

        # Refuse to START a campaign when the tenant is already out of plan
        # minutes. The dialer also skips individual jobs when exhausted, but
        # blocking here means we never enqueue work that can't run and the
        # user gets an immediate, clear reason instead of a campaign that
        # silently dials nothing. 402 Payment Required is the precise code.
        if tenant_id:
            from app.domain.services.minutes_quota import tenant_minutes_status
            minutes = await tenant_minutes_status(tenant_id)
            if minutes.state == "unavailable":
                raise HTTPException(status_code=503, detail={"code": "metering_unavailable", "message": "AI minute allowance is temporarily unavailable. Retry later."})
            if minutes.exhausted:
                raise HTTPException(
                    status_code=402,
                    detail={
                        "error": "out_of_minutes",
                        "message": (
                            f"You're out of AI minutes. You used {minutes.used_minutes} AI minutes in the current usage period. "
                            "Open Billing to check your balance and available purchase options. "
                            "Included AI minutes renew monthly on an active subscription."
                        ),
                        "allocated": minutes.allocated,
                        "used_minutes": minutes.used_minutes,
                        "remaining_minutes": minutes.remaining_minutes,
                    },
                )

        result = await service.start_campaign(
            campaign_id=campaign_id,
            tenant_id=tenant_id,
            priority_override=priority_override,
            first_speaker=first_speaker,
        )
        
        response_data = {
            "message": result.message,
            "jobs_enqueued": result.jobs_enqueued,
            # D3-14: a large start answers before queueing; GET shows progress.
            "jobs_dispatching": getattr(result, "jobs_dispatching", 0),
            "jobs_withheld": int(getattr(result, "jobs_withheld", 0) or 0),
            "queue_stats": result.queue_stats,
            "campaign": {"id": result.campaign_id, "status": "running"}
        }

        # Store for idempotency (encoded as FastAPI encodes the response, so a
        # UUID or datetime cannot fail after the campaign started; QA F2-09)
        if idempotency_key:
            await store_idempotent_response(request, 200, json.dumps(jsonable_encoder(response_data)))

        if tenant_id:
            # stream_events is under FORCE ROW LEVEL SECURITY (migration 0013);
            # a bare pool acquisition never sets app.current_tenant_id, so every
            # insert here was rejected (day0923/DAY.talky-api.errorish.log,
            # 7x "Campaign started" 09-22/23) and the activity feed stayed
            # empty. emit_event_via_pool sets the GUC via acquire_with_tenant.
            await emit_event_via_pool(
                db_client.pool,
                tenant_id=tenant_id,
                category="campaign",
                title="Campaign started",
                description=f"Campaign began processing — {result.jobs_enqueued} jobs queued.",
                related_campaign_id=str(result.campaign_id),
                actor_user_id=current_user.id,
                metadata={"jobs_enqueued": result.jobs_enqueued},
            )

        return response_data
    except CampaignNotFoundError:
        if idempotency_key:
            await release_idempotency_lock(request)
        raise HTTPException(status_code=404, detail="Campaign not found")
    except CampaignDirectionError as e:
        if idempotency_key:
            await release_idempotency_lock(request)
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inbound_campaign_managed_separately",
                "message": e.message,
                "campaign_ids": [str(campaign_id)],
            },
        )
    except CampaignStateError as e:
        if idempotency_key:
            await release_idempotency_lock(request)
        raise HTTPException(status_code=400, detail=e.message)
    except CampaignReadinessError as e:
        if idempotency_key:
            await release_idempotency_lock(request)
        raise HTTPException(status_code=409, detail={"error": "campaign_not_ready", "reason_code": e.reason_code, "message": e.message})
    except CampaignPermissionCheckUnavailable as e:
        # Retryable, and written for the customer: nothing was queued and the
        # campaign was not started (campaign_service logs the failed read).
        if idempotency_key:
            await release_idempotency_lock(request)
        raise HTTPException(status_code=503, detail=e.message)
    except CampaignError as e:
        if idempotency_key:
            await release_idempotency_lock(request)
        logger.error(f"Campaign service error for {campaign_id}: {e}")
        raise HTTPException(status_code=e.status_code, detail="Failed to start campaign")
    except HTTPException:
        # Our own deliberate HTTP errors (e.g. the 402 out-of-minutes gate
        # above) must propagate with their real status code, not be masked
        # as a 500 by the catch-all below.
        if idempotency_key:
            await release_idempotency_lock(request)
        raise
    except Exception as e:
        if idempotency_key:
            await release_idempotency_lock(request)
        logger.error(f"Unexpected error starting campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Internal server error")


@router.post("/{campaign_id}/pause", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def pause_campaign(
    campaign_id: ResourceUUID,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """Pause a campaign — delegates to CampaignService.

    ``get_current_user`` is required so the per-request RLS tenant
    context is set; without it the campaign lookup inside the service
    returns nothing and the user sees a spurious 404. Same fix as
    ``start_campaign`` / ``stop_campaign``.
    """
    try:
        if not current_user.tenant_id:
            raise HTTPException(
                status_code=400,
                detail="Current user is not associated with a tenant",
            )
        service = _get_campaign_service(db_client)
        _reject_inbound_campaign_mutation(
            db_client,
            [campaign_id],
            tenant_id=current_user.tenant_id,
        )
        campaign = await service.pause_campaign(
            campaign_id,
            tenant_id=current_user.tenant_id,
        )
        termination = campaign.get("termination_summary") or {}
        deferred = int(
            termination.get("deferred", termination.get("unconfirmed", 0)) or 0
        )
        termination_status = str(termination.get("status") or "lookup_failed")
        if termination_status == "confirmed":
            message = f"Campaign {campaign_id} paused"
        elif termination_status == "partial":
            message = (
                f"Campaign {campaign_id} paused; {deferred} call(s) are still "
                "ending and will be retried automatically"
            )
        else:
            message = (
                f"Campaign {campaign_id} paused, but live-call cleanup could "
                "not be verified"
            )

        if current_user.tenant_id:
            # See start_campaign's comment: a bare pool acquisition has no
            # tenant GUC and FORCE RLS rejects the insert.
            await emit_event_via_pool(
                db_client.pool,
                tenant_id=current_user.tenant_id,
                category="user_action",
                title="Campaign paused",
                description=message,
                related_campaign_id=str(campaign_id),
                actor_user_id=current_user.id,
                metadata={"termination_summary": termination},
            )

        return {
            "message": message,
            "campaign": campaign,
            "termination_summary": termination,
        }
    except CampaignNotFoundError:
        raise HTTPException(status_code=404, detail="Campaign not found")
    except CampaignDirectionError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inbound_campaign_managed_separately",
                "message": exc.message,
                "campaign_ids": [str(campaign_id)],
            },
        )
    except CampaignStateError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error pausing campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to pause campaign")


@router.post("/{campaign_id}/stop", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def stop_campaign(
    campaign_id: ResourceUUID,
    clear_queue: bool = Query(False, description="Clear pending jobs from queue"),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """
    Stop a campaign — delegates to CampaignService.

    ``get_current_user`` is required so the per-request RLS tenant
    context is set; without it the campaign lookup returns nothing
    and the user sees a spurious 404. Same fix as ``start_campaign``
    / ``pause_campaign``.

    Args:
        campaign_id: Campaign UUID
        clear_queue: If True, mark pending jobs as skipped
    """
    try:
        if not current_user.tenant_id:
            raise HTTPException(
                status_code=400,
                detail="Current user is not associated with a tenant",
            )
        service = _get_campaign_service(db_client)
        _reject_inbound_campaign_mutation(
            db_client,
            [campaign_id],
            tenant_id=current_user.tenant_id,
        )
        campaign = await service.stop_campaign(
            campaign_id,
            clear_queue=clear_queue,
            tenant_id=current_user.tenant_id,
        )
        termination = campaign.get("termination_summary") or {}
        deferred = int(
            termination.get("deferred", termination.get("unconfirmed", 0)) or 0
        )
        termination_status = str(termination.get("status") or "lookup_failed")
        if termination_status == "confirmed":
            message = f"Campaign {campaign_id} stopped"
        elif termination_status == "partial":
            message = (
                f"Campaign {campaign_id} stopped; {deferred} call(s) are still "
                "ending and will be retried automatically"
            )
        else:
            message = (
                f"Campaign {campaign_id} stopped, but live-call cleanup could "
                "not be verified"
            )

        if current_user.tenant_id:
            # See start_campaign's comment: a bare pool acquisition has no
            # tenant GUC and FORCE RLS rejects the insert.
            await emit_event_via_pool(
                db_client.pool,
                tenant_id=current_user.tenant_id,
                category="user_action",
                title="Campaign stopped",
                description=message
                            + (" Pending jobs cleared." if clear_queue else ""),
                related_campaign_id=str(campaign_id),
                actor_user_id=current_user.id,
                metadata={
                    "clear_queue": clear_queue,
                    "termination_summary": termination,
                },
            )

        return {
            "message": message,
            "campaign": campaign,
            "termination_summary": termination,
        }
    except CampaignNotFoundError:
        raise HTTPException(status_code=404, detail="Campaign not found")
    except CampaignDirectionError as exc:
        raise HTTPException(
            status_code=409,
            detail={
                "error": "inbound_campaign_managed_separately",
                "message": exc.message,
                "campaign_ids": [str(campaign_id)],
            },
        )
    except CampaignStateError as exc:
        raise HTTPException(status_code=400, detail=exc.message)
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error stopping campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to stop campaign")


@router.delete("/{campaign_id}", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_DELETE))])
async def delete_campaign(
    campaign_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
):
    """Soft-delete a campaign.

    Marks status='deleted' (``list_campaigns`` filters these out) rather
    than hard-deleting, so the campaign's calls/leads history and any FK
    references are preserved — mirroring how contacts are soft-deleted.
    A running campaign is stopped and its pending dialer jobs cleared
    first so the dialer can't keep placing calls for a deleted campaign.

    ``get_current_user`` is required so the per-request RLS tenant context
    is set; without it the lookup/update matches no rows and the caller
    gets a spurious 404 (same rationale as start/stop/pause).

    NOTE: before this endpoint existed the frontend 'Delete' button called
    the STOP endpoint and only hid the row from its local cache, so the
    campaign reappeared on refresh. This is the real delete.
    """
    try:
        if not current_user.tenant_id:
            raise HTTPException(
                status_code=400,
                detail="Current user is not associated with a tenant",
            )
        _reject_inbound_campaign_mutation(
            db_client,
            [campaign_id],
            tenant_id=current_user.tenant_id,
        )
        # Confirm it exists for THIS tenant (RLS-scoped) before mutating.
        existing = (
            db_client.table("campaigns")
            .select("id, status")
            .eq("id", campaign_id)
            .eq("tenant_id", current_user.tenant_id)
            .neq("status", "deleted")
            .execute()
        )
        if not existing.data:
            raise HTTPException(status_code=404, detail="Campaign not found")

        # Best-effort stop + clear queue so a running campaign stops dialing.
        # Already-stopped/draft campaigns raise or no-op here — that's fine.
        # from_statuses=None: delete stops whatever it removes (D3-17).
        try:
            service = _get_campaign_service(db_client)
            await service.stop_campaign(
                campaign_id,
                clear_queue=True,
                tenant_id=current_user.tenant_id,
                from_statuses=None,
            )
        except CampaignNotFoundError:
            raise HTTPException(status_code=404, detail="Campaign not found")
        except Exception as stop_err:
            logger.info(
                f"delete_campaign: stop step skipped for {campaign_id}: {stop_err}"
            )

        _update_owned_outbound_campaign(
            db_client,
            campaign_id=campaign_id,
            tenant_id=current_user.tenant_id,
            payload={"status": "deleted"},
            operation="delete campaign",
        )

        if current_user.tenant_id:
            # See start_campaign's comment: a bare pool acquisition has no
            # tenant GUC and FORCE RLS rejects the insert.
            await emit_event_via_pool(
                db_client.pool,
                tenant_id=current_user.tenant_id,
                category="user_action",
                title="Campaign deleted",
                description="Operator deleted the campaign.",
                related_campaign_id=str(campaign_id),
                actor_user_id=current_user.id,
            )

        logger.info(f"Campaign {campaign_id} soft-deleted by {current_user.id}")
        return {"message": f"Campaign {campaign_id} deleted"}
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error deleting campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to delete campaign")


@router.get("/{campaign_id}/jobs", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ))])
async def get_campaign_jobs(
    campaign_id: ResourceUUID,
    status: Optional[str] = Query(None, description="Filter by job status"),
    page: int = Query(1, ge=1, le=10001),
    page_size: int = Query(20, ge=1, le=100),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """Get dialer jobs for a campaign.

    ``get_current_user`` is required so the per-request RLS tenant
    context is set on the connection; without it the SELECT returns
    zero rows. Same fix as the sibling stats / contacts endpoints.
    """
    offset = pagination_offset(page, page_size)
    try:
        # RLS now scopes to the current tenant automatically. If
        # current_user has no tenant_id, return empty rather than 500.
        if not current_user.tenant_id:
            return {"jobs": [], "total": 0, "page": page, "page_size": page_size}

        # Explicit tenant predicate: the prod app role has bypassed RLS, so a
        # foreign campaign UUID must not return that tenant's queue rows.
        query = db_client.table("dialer_jobs").select(
            "*", count="exact"
        ).eq("campaign_id", campaign_id).eq("tenant_id", current_user.tenant_id)
        
        if status:
            query = query.eq("status", status)
        
        response = query.order("created_at", desc=True).range(offset, offset + page_size - 1).execute()
        
        return {
            "jobs": response.data,
            "total": response.count,
            "page": page,
            "page_size": page_size
        }
    except Exception as e:
        logger.error(f"Error fetching jobs for campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch campaign jobs")


@router.get("/minutes/status")
async def get_minutes_status(
    current_user: CurrentUser = Depends(get_current_user),
):
    """This tenant's monthly call-minute quota.

    Drives the frontend's remaining-minutes display and the disabled
    state of the Start button. Same figure the dialer and the
    start-campaign gate use (shared ``minutes_quota`` helper), so the UI
    never says "go" when the backend will say "out of minutes". A static
    two-segment path so it can't be shadowed by ``/{campaign_id}``.
    """
    require_workspace(current_user)
    from app.domain.services.minutes_quota import tenant_minutes_status
    tenant_id = current_user.tenant_id
    status = await tenant_minutes_status(tenant_id) if tenant_id else None
    if status is None or status.state == "unavailable":
        raise HTTPException(status_code=503, detail={"code": "metering_unavailable", "message": "AI minute allowance is temporarily unavailable."})
    return status.as_dict()


def _campaign_activity(
    campaign_status: Optional[str],
    blocking_reason: Optional[dict],
    job_status_counts: Optional[dict] = None,
) -> dict:
    """What is this campaign actually DOING right now, and why?

    Fixes the "campaign placed zero calls and reported itself completed"
    failure. A campaign held by its calling window has DEFERRED its work —
    describing that as ``completed`` tells the user the job is done when in
    fact nothing was dialled.

    Why a separate field instead of a new ``campaigns.status`` value
    ---------------------------------------------------------------
    ``campaigns.status`` is a bare ``varchar(50)`` with no CHECK constraint,
    so a new value like ``waiting`` would insert fine — but it is read in
    several places that switch on the exact string and silently fall through
    on an unknown one:

      * ``dialer_worker._get_active_tenant_ids`` and
        ``_get_campaign_status`` gate every dial on
        ``status IN ('running','active')`` — a campaign flipped to
        ``waiting`` would STOP being dialled at all, turning a temporary
        schedule pause into a permanent one. That alone rules the new-status
        option out.
      * ``campaign_service.start_campaign`` rejects a restart based on
        ``status == "running"``.
      * The dashboard and campaign pages colour-code on the literal strings
        ``running`` / ``paused`` / ``completed`` / ``stopped`` and render
        anything else raw.

    So: keep ``status`` truthful and untouched (it stays ``running`` — the
    campaign IS running, it is simply between windows) and expose the richer
    truth additively here. Blast radius: one new key in this endpoint's JSON.
    Nothing reads it yet, nothing breaks if it is ignored, and no existing
    consumer of ``status`` changes behaviour.
    """
    counts = job_status_counts or {}
    active = sum(
        int(counts.get(k, 0) or 0)
        for k in ("pending", "queued", "retry_scheduled", "processing", "calling")
    )
    code = (blocking_reason or {}).get("code")
    state = "idle"
    if campaign_status in ("running", "active"):
        state = "dialing" if not code else "blocked"
        if code in ("schedule_day_not_allowed", "schedule_outside_window"):
            # THE important case: waiting, not finished.
            state = "waiting_for_calling_window"
        elif code == "testing_mode_schedule_bypassed":
            state = "dialing_testing_override"
    elif campaign_status == "paused":
        state = "paused"
    elif campaign_status in ("stopped", "cancelled", "completed"):
        state = campaign_status

    return {
        "state": state,
        # True whenever work remains but is deferred rather than done — the
        # single flag a caller needs in order NOT to say "completed".
        "work_remaining": bool(active),
        "waiting_on_schedule": state == "waiting_for_calling_window",
        "schedule_override_active": code == "testing_mode_schedule_bypassed",
        "reason_code": code,
        "next_eligible_at": (blocking_reason or {}).get("next_eligible_at"),
    }


_STATS_JOBS_SQL = """
    SELECT status, COUNT(*) AS n
      FROM dialer_jobs
     WHERE campaign_id = $1::uuid AND tenant_id = $2::uuid
     GROUP BY status
"""

_STATS_CALLS_SQL = """
    SELECT outcome,
           COUNT(*) AS n,
           COUNT(*) FILTER (
               WHERE COALESCE(goal_achieved, FALSE)
                  OR (jsonb_typeof(summary_json) = 'object'
                      AND (summary_json->>'outcome') ~* '^[[:space:]]*(qualified|callback)')
           ) AS goals
      FROM calls
     WHERE campaign_id = $1::uuid AND tenant_id = $2::uuid
       AND is_test IS NOT TRUE
     GROUP BY outcome
"""

_STATS_STRING_SUMMARY_SQL = """
    SELECT summary_json #>> '{}' AS raw
      FROM calls
     WHERE campaign_id = $1::uuid AND tenant_id = $2::uuid
       AND jsonb_typeof(summary_json) = 'string'
       AND NOT COALESCE(goal_achieved, FALSE)
       AND is_test IS NOT TRUE
"""


@router.get("/{campaign_id}/stats", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ))])
async def get_campaign_stats(
    campaign_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """Get statistics for a campaign.

    ``get_current_user`` is required so the per-request RLS tenant
    context (``app.current_tenant_id``) is set on the connection;
    without it the SELECT returns zero rows and the detail page's
    Promise.all bailout shows a 404 — even though the campaign exists
    in the DB. This is the same fix already applied to ``get_campaign``;
    keep stats / contacts / jobs in sync.
    """
    try:
        if not current_user.tenant_id:
            raise HTTPException(404, "Campaign not found")
        # Get campaign — RLS scopes to the current tenant automatically
        # once get_current_user is in the dependency chain.
        campaign_response = (db_client.table("campaigns").select("*")
                             .eq("id", campaign_id).eq("tenant_id", current_user.tenant_id).execute())
        if not campaign_response.data:
            raise HTTPException(status_code=404, detail="Campaign not found")

        campaign = campaign_response.data[0]
        # Defense-in-depth tenant check matching ``get_campaign`` —
        # protects against a future RLS misconfiguration leaking other
        # tenants' rows through this endpoint.
        row_tenant = campaign.get("tenant_id")
        row_tenant_str = str(row_tenant) if row_tenant is not None else None
        if current_user.tenant_id and row_tenant_str not in (None, current_user.tenant_id):
            raise HTTPException(status_code=404, detail="Campaign not found")
        
        # Aggregate in SQL (one GROUP BY each) instead of pulling every
        # dialer_jobs / calls row (with summary_json) into Python on each ~7s
        # poll. Explicit tenant_id predicates: the prod app role bypasses RLS.
        scope_tenant = row_tenant_str or current_user.tenant_id
        if not scope_tenant:
            raise HTTPException(status_code=404, detail="Campaign not found")

        cache_key = (db_client.pool, scope_tenant, str(campaign_id), campaign.get("updated_at"))
        cached = _campaign_stats_cache.get(cache_key)
        if cached is not None and cached[0] > _stats_now():
            snapshot = deepcopy(cached[1])
            status_counts = snapshot["job_status_counts"]
            outcome_counts = snapshot["call_outcome_counts"]
            goals_achieved = snapshot["goals_achieved"]
            total_leads = snapshot["total_leads"]
            qualified_leads = snapshot["qualified_leads"]
        else:
            # "goals_achieved" = the live resolver flag OR the post-call AI verdict
            # reading as a success (qualified/callback). The goal_achieved flag alone
            # is currently never set on the call path, so the AI summary verdict is
            # the real success signal — without this the card sticks at 0 even when
            # calls clearly qualified leads.
            import json as _json
            async with acquire_with_tenant(db_client.pool, scope_tenant) as conn:
                job_rows = await conn.fetch(_STATS_JOBS_SQL, campaign_id, scope_tenant)
                call_rows = await conn.fetch(_STATS_CALLS_SQL, campaign_id, scope_tenant)
                # A summary_json stored as a JSON *string* (double-encoded) cannot
                # be read with ->> ; the handful of such rows are parsed here.
                string_rows = await conn.fetch(_STATS_STRING_SUMMARY_SQL, campaign_id, scope_tenant)

            status_counts = {}
            for row in job_rows:
                status = row["status"]
                status_counts[status] = status_counts.get(status, 0) + int(row["n"])

            outcome_counts = {}
            goals_achieved = 0
            for row in call_rows:
                outcome = row["outcome"]
                outcome_counts[outcome] = outcome_counts.get(outcome, 0) + int(row["n"])
                goals_achieved += int(row["goals"])
            for row in string_rows:
                try:
                    sj = _json.loads(row["raw"])
                except Exception:
                    sj = None
                verdict = str((sj or {}).get("outcome") or "").strip().lower() if isinstance(sj, dict) else ""
                if verdict.startswith("qualified") or verdict.startswith("callback"):
                    goals_achieved += 1

            # Real contact + qualified-lead counts. The campaigns.total_leads column
            # drifts (set at create, not updated on bulk contact upload — it showed 1
            # while 5 contacts existed), so count the leads table directly.
            total_leads = (
                db_client.table("leads").select("id", count="exact")
                .eq("campaign_id", campaign_id).eq("tenant_id", scope_tenant).neq("status", "deleted").execute().count or 0
            )
            qualified_leads = (
                db_client.table("leads").select("id", count="exact")
                .eq("campaign_id", campaign_id).eq("tenant_id", scope_tenant).eq("is_lead", True)
                .neq("status", "deleted").execute().count or 0
            )

            _campaign_stats_cache.pop(cache_key, None)
            while len(_campaign_stats_cache) >= _CAMPAIGN_STATS_MAX:
                _campaign_stats_cache.popitem(last=False)
            _campaign_stats_cache[cache_key] = (_stats_now() + _CAMPAIGN_STATS_TTL, deepcopy({
                "job_status_counts": status_counts, "call_outcome_counts": outcome_counts,
                "goals_achieved": goals_achieved, "total_leads": total_leads, "qualified_leads": qualified_leads,
            }))

        # Why isn't this campaign dialling right now? The dialer publishes its
        # current structured block reason per campaign (Redis, written by
        # app/domain/services/dialer/block_state.py); this endpoint is already
        # polled every ~7s by the campaign page, so reading it here surfaces
        # the reason LIVE without inventing a new transport. Best-effort: a
        # Redis problem degrades to "no reason known", never a 500.
        blocking_reason = None
        try:
            from app.core.container import get_container
            from app.domain.services.dialer.block_state import read_block_reason

            container = get_container()
            blocking_reason = await read_block_reason(
                getattr(container, "redis", None), campaign_id,
            )
        except Exception as exc:  # noqa: BLE001
            logger.debug("campaign %s blocking-reason read failed: %s", campaign_id, exc)

        # A campaign that placed no calls because it is WAITING for its
        # calling window has DEFERRED its work, not finished it. `activity`
        # is the honest answer for any surface that would otherwise infer
        # "completed" from "nothing left in flight" — see the note on
        # `_campaign_activity` for why this is a separate field rather than a
        # new `campaigns.status` value.
        activity = _campaign_activity(campaign.get("status"), blocking_reason, status_counts)

        return {
            "campaign_id": campaign_id,
            "campaign_status": campaign.get("status"),
            "total_leads": total_leads,
            "qualified_leads": qualified_leads,
            "job_status_counts": status_counts,
            "call_outcome_counts": outcome_counts,
            "goals_achieved": goals_achieved,
            "blocking_reason": blocking_reason,
            "activity": activity,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error fetching stats for campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to fetch campaign stats")


# =============================================================================
# Day 9: Contact Management Endpoints
# =============================================================================

def _split_contact_full_name(full_name: Optional[str]) -> tuple[Optional[str], Optional[str]]:
    """Split the single Full name field used by the UI into the database parts.

    ``leads.full_name`` is generated from first_name + last_name, so write paths
    must never try to insert it directly. Keeping the split here also makes CSV
    and manual contacts produce the same stored shape.
    """
    parts = (full_name or "").strip().split()
    if not parts:
        return None, None
    return parts[0], " ".join(parts[1:]) or None


def _resolved_contact_names(contact: ContactCreate | ContactUpdate) -> tuple[Optional[str], Optional[str]]:
    first = (contact.first_name or "").strip() or None
    last = (contact.last_name or "").strip() or None
    if not first and not last and getattr(contact, "full_name", None):
        return _split_contact_full_name(contact.full_name)
    return first, last


def _normalized_optional_numbers(contact: ContactCreate | ContactUpdate, country: Optional[str]) -> dict:
    """mobile_number / business_number follow the dial number's rule (D2-9).

    Each supplied, non-blank optional number is normalised to E.164 with the
    same country; every bad one is reported as its own field error (422).
    """
    values: dict = {}
    errors: list[dict] = []
    for field in ("mobile_number", "business_number"):
        if field not in contact.model_fields_set:
            continue
        raw = (getattr(contact, field, None) or "").strip()
        if not raw:
            continue
        try:
            values[field] = normalize_phone_number(raw, default_country=country)
        except ValueError:
            errors.append({"row": 1, "field": field, "message": phone_number_error(raw, country)})
    if errors:
        raise HTTPException(status_code=422, detail=errors)
    return values


def _contact_custom_fields(contact: ContactCreate | ContactUpdate, existing: Optional[dict] = None) -> dict:
    fields = dict(existing or {})
    supplied = getattr(contact, "custom_fields", None)
    if isinstance(supplied, dict):
        fields.update(supplied)
    # ``mobile_number`` remains an additional contact number while
    # ``phone_number`` is the canonical number the dialler calls. It lives in
    # custom_fields until the schema gains an explicit primary-phone selector.
    if "mobile_number" in contact.model_fields_set:
        mobile = (getattr(contact, "mobile_number", None) or "").strip()
        if mobile:
            fields["mobile_number"] = mobile
        else:
            fields.pop("mobile_number", None)
    return fields


def campaign_default_country(campaign: Optional[dict]) -> str:
    from app.domain.services.phone_number_normalizer import campaign_country
    return campaign_country(campaign)


def _contact_response(row: dict) -> dict:
    """Expose the user-facing full/mobile values consistently on every path."""
    out = dict(row or {})
    custom = out.get("custom_fields") if isinstance(out.get("custom_fields"), dict) else {}
    out["mobile_number"] = custom.get("mobile_number") or out.get("phone_number")
    out["full_name"] = out.get("full_name") or " ".join(
        part for part in (out.get("first_name"), out.get("last_name")) if part
    ).strip() or None
    return out


@router.post("/{campaign_id}/contacts", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def add_contact_to_campaign(
    campaign_id: ResourceUUID,
    contact: ContactCreate,
    current_user: CurrentUser = Depends(get_current_user),
    supabase: Client = Depends(get_db_client)
):
    """
    Add a single contact (lead) to a campaign.
    
    Day 9 Endpoint: POST /campaigns/{id}/contacts
    
    Features:
    - Validates campaign exists
    - Normalizes phone number to E.164 format
    - Checks for duplicate phone within campaign
    - Creates lead record with pending status
    
    Returns:
        Created lead object
    """
    db_client = supabase
    # The customer's permission confirmation is checked before anything is read or written.
    from app.api.v1.endpoints._outbound_campaign import outbound_campaign_conflict
    from app.api.v1.endpoints.contact_lists import (
        create_contact_list, resolve_contact_permission,
    )
    from app.domain.services.campaign_direction_guard import OutboundCampaignDirectionConflict
    permission = resolve_contact_permission(contact.permission)
    try:
        # 1. Validate campaign exists, belongs to the current tenant and is an
        #    outbound campaign before any lead lookup or write.
        #    `script_config` is selected because step 2 reads the campaign's
        #    country out of it. It was NOT in this projection before, so
        #    `campaign.get("script_config")` was always None and T2.5's
        #    per-campaign country silently never applied on this path — every
        #    manually added number normalised as US regardless of the campaign.
        campaign = require_owned_outbound_campaign(
            db_client,
            campaign_id,
            tenant_id=current_user.tenant_id,
            extra_columns=("name", "status", "script_config"),
        )

        # 2. Normalize phone number — T2.5 uses the campaign's
        # default country (from script_config.campaign_slots or
        # top-level default_country_code) so non-US campaigns route
        # correctly. Falls back to US when not configured.
        from app.api.v1.endpoints.contacts import _resolve_country
        default_country = _resolve_country(db_client, current_user.tenant_id, campaign, contact.default_country)

        # Every account uses the same valid-only parser.
        try:
            normalized_phone = normalize_phone_number(contact.phone_number, default_country=default_country)
        except ValueError as e:
            raise HTTPException(status_code=422, detail=[{"row": 1, "field": "phone_number", "message": phone_number_error(contact.phone_number, default_country)}]) from e
        contact = contact.model_copy(update=_normalized_optional_numbers(contact, default_country))

        # 3. Look up ANY existing row for this phone (including soft-deleted).
        #    - A live row is a real duplicate -> 409.
        #    - A soft-deleted row gets REVIVED in place (keeps its id, call
        #      history and is_lead/qualified_at) instead of inserting a brand-new
        #      row. Re-adding a previously-deleted contact used to orphan all of
        #      its prior calls and lead status behind a fresh lead_id.
        existing = db_client.table("leads").select(
            "id, status, is_lead, do_not_call"
        ).eq(
            "campaign_id", campaign_id
        ).eq(
            "tenant_id", current_user.tenant_id
        ).eq(
            "phone_number", normalized_phone
        ).execute()
        if getattr(existing, "error", None) is not None:
            raise HTTPException(status_code=500, detail="Failed to add contact")

        live = [r for r in (existing.data or []) if r.get("status") != "deleted"]
        if live:
            raise HTTPException(
                status_code=409,
                detail=f"Phone number {normalized_phone} already exists in this campaign"
            )

        deleted_rows = [r for r in (existing.data or []) if r.get("status") == "deleted"]
        # With a confirmation the contact joins a list that carries it (reused only
        # for the identical confirmation); without one (requirement off) no list.
        list_id = None
        if permission is not None:
            try:
                list_id = create_contact_list(
                    db_client,
                    campaign_id=campaign_id,
                    tenant_id=campaign.get("tenant_id") or current_user.tenant_id,
                    name="Added one at a time",
                    source="manual",
                    permission=permission,
                    confirmed_by=current_user.id,
                )
            except OutboundCampaignDirectionConflict as exc:
                raise outbound_campaign_conflict(
                    campaign_id,
                    message=(
                        "The campaign changed to inbound before the contact write "
                        "completed. Use the inbound campaign lifecycle."
                    ),
                ) from exc
        first_name, last_name = _resolved_contact_names(contact)
        expanded_values = {
            "first_name": first_name,
            "last_name": last_name,
            "email": contact.email,
            "business_number": contact.business_number,
            "company_name": contact.company_name,
            "job_title": contact.job_title,
            "best_time_to_call": contact.best_time_to_call,
            "timezone": contact.timezone,
            "calling_notes": contact.calling_notes,
            "preferred_contact_method": contact.preferred_contact_method,
            "do_not_call": contact.do_not_call,
            "custom_fields": _contact_custom_fields(contact),
        }
        if deleted_rows:
            # Prefer reviving a row that was a qualified lead so we don't lose it.
            deleted_rows.sort(key=lambda r: (0 if r.get("is_lead") else 1))
            revive_id = deleted_rows[0]["id"]
            # Never let the form's default (False) erase an existing
            # do-not-call suppression on the revived row.
            expanded_values["do_not_call"] = bool(
                expanded_values["do_not_call"]
                or any(r.get("do_not_call") for r in deleted_rows)
            )
            revived = db_client.table("leads").update({
                "status": "pending",
                **expanded_values,
                **({"list_id": list_id} if list_id is not None else {}),
            }).eq("id", revive_id).eq(
                "tenant_id", current_user.tenant_id
            ).eq(
                "campaign_id", campaign_id
            ).execute()
            revived_row = _require_contact_write(revived, campaign_id, "revive")
            from app.domain.services.dialer.bulk_ingest import mask_phone

            logger.info(
                "Contact revived in campaign %s: %s (lead %s)",
                campaign_id, mask_phone(normalized_phone), revive_id,
            )
            await _queue_new_contacts_if_running(
                db_client, campaign, campaign_id, current_user.tenant_id, str(revive_id))
            return {
                "message": "Contact added successfully",
                "contact": _contact_response(revived_row)
            }

        # 4. Create lead record
        lead_id = str(uuid.uuid4())
        lead_data = {
            "id": lead_id,
            "tenant_id": campaign.get("tenant_id") or current_user.tenant_id,
            "campaign_id": campaign_id,
            "phone_number": normalized_phone,
            **expanded_values,
            "status": "pending",
            "last_call_result": "pending",
            "call_attempts": 0,
            "created_at": datetime.utcnow().isoformat()
        }
        if list_id is not None:
            lead_data["list_id"] = list_id

        response = db_client.table("leads").insert(lead_data).execute()
        created = _require_contact_write(response, campaign_id, "create")

        from app.domain.services.dialer.bulk_ingest import mask_phone

        logger.info("Contact added to campaign %s: %s", campaign_id, mask_phone(normalized_phone))
        await _count_new_contact_if_running(
            db_client, campaign, campaign_id, current_user.tenant_id,
            do_not_call=bool(expanded_values["do_not_call"]))
        await _queue_new_contacts_if_running(
            db_client, campaign, campaign_id, current_user.tenant_id, lead_id)

        return {
            "message": "Contact added successfully",
            "contact": _contact_response(created)
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error adding contact to campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to add contact")


@router.patch("/{campaign_id}/contacts/{contact_id}", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def update_contact_in_campaign(
    campaign_id: ResourceUUID,
    contact_id: ResourceUUID,
    contact: ContactUpdate,
    current_user: CurrentUser = Depends(get_current_user),
    supabase: Client = Depends(get_db_client),
):
    """Edit a single contact (lead) — phone, name, or email. Only the provided
    fields change. Phone is normalized the same way as add-contact. Tenant-scoped.
    """
    db_client = supabase
    try:
        campaign = require_owned_outbound_campaign(
            db_client,
            campaign_id,
            tenant_id=current_user.tenant_id,
            extra_columns=("script_config", "status"),
        )
        # Same country the Add-Contact and CSV paths use, so all write paths
        # normalise a national-format number identically.
        from app.api.v1.endpoints.contacts import _resolve_country
        default_country = _resolve_country(db_client, current_user.tenant_id, campaign, contact.default_country)
        existing = (
            db_client.table("leads")
            .select("*")
            .eq("id", contact_id)
            .eq("campaign_id", campaign_id)
            .eq("tenant_id", current_user.tenant_id)
            .neq("status", "deleted")
            .execute()
        )
        if getattr(existing, "error", None) is not None:
            raise HTTPException(status_code=500, detail="Failed to update contact")
        if not existing.data:
            raise HTTPException(status_code=404, detail="Contact not found in this campaign")
        contact = contact.model_copy(update=_normalized_optional_numbers(contact, default_country))

        update_payload: dict = {}
        removed_marked = False

        if contact.phone_number is not None:
            try:
                normalized_phone = normalize_phone_number(contact.phone_number, default_country=default_country)
            except ValueError as e:
                raise HTTPException(status_code=422, detail=[{"row": 1, "field": "phone_number", "message": phone_number_error(contact.phone_number, default_country)}]) from e

            # Reject a live duplicate within the campaign (excluding this same lead).
            # A removed row is read too: its do-not-call mark comes with the number.
            dupe = (
                db_client.table("leads").select("id, status, do_not_call")
                .eq("campaign_id", campaign_id)
                .eq("tenant_id", current_user.tenant_id)
                .eq("phone_number", normalized_phone)
                .neq("id", contact_id)
                .execute()
            )
            if getattr(dupe, "error", None) is not None:
                raise HTTPException(status_code=500, detail="Failed to update contact")
            dupe_rows = dupe.data or []
            if any(r.get("status") != "deleted" for r in dupe_rows):
                raise HTTPException(
                    status_code=409,
                    detail=f"Phone number {normalized_phone} already exists in this campaign",
                )
            removed_marked = any(
                r.get("status") == "deleted" and bool(r.get("do_not_call"))
                for r in dupe_rows
            )
            update_payload["phone_number"] = normalized_phone

        provided = contact.model_fields_set
        if "full_name" in provided:
            first_name, last_name = _split_contact_full_name(contact.full_name)
            update_payload["first_name"] = first_name
            update_payload["last_name"] = last_name
        else:
            if "first_name" in provided:
                update_payload["first_name"] = contact.first_name
            if "last_name" in provided:
                update_payload["last_name"] = contact.last_name

        for field_name in (
            "email", "business_number", "company_name", "job_title",
            "best_time_to_call", "timezone", "calling_notes",
            "preferred_contact_method", "do_not_call",
        ):
            if field_name in provided:
                update_payload[field_name] = getattr(contact, field_name)

        if "mobile_number" in provided or "custom_fields" in provided:
            update_payload["custom_fields"] = _contact_custom_fields(
                contact,
                existing.data[0].get("custom_fields"),
            )

        if not update_payload:
            raise HTTPException(status_code=400, detail="No fields to update")

        # A queued / retry job carries its own copy of the phone number, so an
        # edit would leave the OLD number dialled (and retried). Cancel the
        # lead's not-yet-originated jobs first so start re-queues with the new
        # number; failing here (rather than swallowing) keeps the edit from
        # reporting success while the old number is still queued. In-flight
        # (processing/calling) jobs keep their ownership.
        phone_changed = (
            "phone_number" in update_payload
            and update_payload["phone_number"] != existing.data[0].get("phone_number")
        )
        # The mark of a removed contact with this number comes with the number
        # (as in the add's revive); it wins over the form's value.
        takes_dnc_mark = phone_changed and removed_marked
        if takes_dnc_mark:
            update_payload["do_not_call"] = True
        cancelled_any = False
        if phone_changed:
            from app.domain.services.dialer.job_lifecycle import (
                NOT_ORIGINATED_JOB_STATUSES,
                REASON_LEAD_REMOVED,
            )
            cancelled_jobs = db_client.table("dialer_jobs").update({
                "status": "cancelled",
                "failure_reason": REASON_LEAD_REMOVED,
                "last_error": "contact_phone_changed",
            }).eq("lead_id", str(contact_id)).eq(
                "tenant_id", current_user.tenant_id,
            ).in_(
                "status", list(NOT_ORIGINATED_JOB_STATUSES),
            ).execute()
            if getattr(cancelled_jobs, "error", None) is not None:
                raise HTTPException(status_code=500, detail="Failed to update contact")
            cancelled_any = bool(getattr(cancelled_jobs, "data", None))

        try:
            resp = (
                db_client.table("leads")
                .update(update_payload)
                .eq("id", contact_id)
                .eq("tenant_id", current_user.tenant_id)
                .eq("campaign_id", campaign_id)
                .neq("status", "deleted")
                .execute()
            )
            updated = _require_contact_write(resp, campaign_id, "update")
        except Exception:
            if cancelled_any:
                # The number is unchanged, so the contact is only made selectable
                # again; nothing is queued, because that would ring the number
                # being replaced.
                release_called_contact(
                    db_client, tenant_id=current_user.tenant_id,
                    campaign_id=campaign_id, contact_id=contact_id)
            raise
        logger.info("Contact %s updated in campaign %s", contact_id, campaign_id)
        if phone_changed:
            # Both status resets run only after the save has succeeded.
            if cancelled_any:
                # A cancelled retry leaves the lead 'called', which no Start
                # selects: move it back so the new number is dialled (G-F8).
                release_called_contact(
                    db_client, tenant_id=current_user.tenant_id,
                    campaign_id=campaign_id, contact_id=contact_id)
            reset_invalid_number_skip(
                db_client, tenant_id=current_user.tenant_id,
                campaign_id=campaign_id, contact_id=contact_id)
            if not takes_dnc_mark:
                await _queue_new_contacts_if_running(
                    db_client, campaign, campaign_id, current_user.tenant_id, str(contact_id))
        body = {"message": "Contact updated successfully", "contact": _contact_response(updated)}
        if takes_dnc_mark:
            body["warning"] = DNC_MARK_TAKEN
        return body

    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error updating contact {contact_id} in campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to update contact")


@router.get("/{campaign_id}/contacts", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_READ))])
async def list_campaign_contacts(
    campaign_id: ResourceUUID,
    page: int = Query(1, ge=1, le=10001, description="Page number (1-indexed)"),
    page_size: int = Query(50, ge=1, le=100, description="Items per page"),
    status: Optional[str] = Query(None, description="Filter by status (pending, called, completed, dnc)"),
    last_call_result: Optional[str] = Query(None, description="Filter by last call result"),
    list_id: Optional[str] = Query(None, description="Filter by contact list id, or 'ungrouped' for leads with no list"),
    search: Optional[str] = Query(None, description="Case-insensitive phone_number substring match"),
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """
    List all contacts (leads) for a campaign with pagination.

    Day 9 Endpoint: GET /campaigns/{id}/contacts

    ``get_current_user`` is required so the per-request RLS tenant
    context (``app.current_tenant_id``) is set on the connection;
    without it the campaign-existence SELECT returns zero rows and the
    endpoint 404s even though the campaign is owned by the calling
    user. Same fix as ``get_campaign`` and ``get_campaign_stats``.

    Features:
    - Paginated response
    - Filter by status (pending, called, completed, dnc)
    - Filter by last_call_result (pending, answered, no_answer, busy, failed, voicemail, goal_achieved)
    - Ordered by created_at descending

    Returns:
        Paginated list of contacts with their call status
    """
    require_workspace(current_user)
    offset = pagination_offset(page, page_size)
    try:
        # 1. Validate campaign exists. RLS scopes to the current tenant
        # automatically now that get_current_user is in the chain.
        campaign_response = db_client.table("campaigns").select("id, tenant_id").eq("id", campaign_id).execute()
        if getattr(campaign_response, "error", None) is not None:
            raise HTTPException(status_code=500, detail="The request could not be completed.")
        if not campaign_response.data:
            raise HTTPException(status_code=404, detail="Campaign not found")
        # Defense-in-depth tenant check.
        row_tenant = campaign_response.data[0].get("tenant_id")
        row_tenant_str = str(row_tenant) if row_tenant is not None else None
        if current_user.tenant_id and row_tenant_str not in (None, current_user.tenant_id):
            raise HTTPException(status_code=404, detail="Campaign not found")
        
        # 2. Build query
        query = db_client.table("leads").select(
            "*", count="exact"
        ).eq("campaign_id", campaign_id).neq("status", "deleted")
        if current_user.tenant_id:
            query = query.eq("tenant_id", current_user.tenant_id)

        # Apply filters
        if status:
            query = query.eq("status", status)
        if last_call_result:
            query = query.eq("last_call_result", last_call_result)
        # Contact-list filter: a real list id → exact match; the synthetic
        # 'ungrouped' sentinel → leads with no list_id (always-active bucket).
        if list_id:
            if list_id.lower() == "ungrouped":
                query = query.is_("list_id", None)
            else:
                query = query.eq("list_id", list_id)
        # Search matches a phone_number substring (case-insensitive). Kept to a
        # single indexed column so pagination + counts stay correct.
        if search:
            query = query.ilike("phone_number", f"%{search}%")

        # 3. Apply pagination
        response = query.order(
            "created_at", desc=True
        ).range(
            offset, offset + page_size - 1
        ).execute()
        if getattr(response, "error", None) is not None:
            raise HTTPException(status_code=500, detail="The request could not be completed.")

        return {
            "items": [_contact_response(row) for row in (response.data or [])],
            "page": page,
            "page_size": page_size,
            "total": response.count or 0
        }
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error listing contacts for campaign {campaign_id}: {e}")
        raise HTTPException(status_code=500, detail=safe_exception_message(e, 'The request could not be completed.'))


@router.delete("/{campaign_id}/contacts/{contact_id}", dependencies=[Depends(require_permission(Permission.CAMPAIGNS_UPDATE))])
async def remove_contact_from_campaign(
    campaign_id: ResourceUUID,
    contact_id: ResourceUUID,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client)
):
    """
    Remove a contact from a campaign (soft delete).

    ``get_current_user`` is required so the per-request RLS tenant
    context is set; without it the contact existence SELECT returns
    zero rows and the endpoint 404s. Same fix as the sibling list /
    add contact endpoints.

    Sets status to 'deleted' rather than actually deleting,
    preserving history for analytics.
    """
    try:
        require_owned_outbound_campaign(
            db_client,
            campaign_id,
            tenant_id=current_user.tenant_id,
        )
        # Verify contact belongs to campaign
        existing = db_client.table("leads").select("id").eq(
            "id", contact_id
        ).eq(
            "campaign_id", campaign_id
        ).eq(
            "tenant_id", current_user.tenant_id
        ).execute()
        if getattr(existing, "error", None) is not None:
            raise HTTPException(status_code=500, detail="Failed to remove contact")

        if not existing.data:
            raise HTTPException(status_code=404, detail="Contact not found in this campaign")

        # Soft delete
        response = db_client.table("leads").update({
            "status": "deleted"
        }).eq("id", contact_id).eq(
            "tenant_id", current_user.tenant_id
        ).eq(
            "campaign_id", campaign_id
        ).execute()
        _require_contact_write(response, campaign_id, "remove")

        # Soft-delete leaves the leads row, so the FK cascade does NOT remove
        # this lead's dialer jobs — they'd keep dialing a number you just
        # removed. Cancel its active jobs so the number truly vanishes.
        cancelled = 0
        try:
            from app.domain.services.dialer.job_lifecycle import (
                cancel_active_jobs_for_lead,
                REASON_LEAD_REMOVED,
            )
            cancelled = cancel_active_jobs_for_lead(
                db_client, contact_id, reason=REASON_LEAD_REMOVED,
                tenant_id=current_user.tenant_id,
            )
        except Exception as exc:
            cancelled = None
            logger.error(
                "remove_contact: queued calls not cancelled contact=%s error_type=%s",
                contact_id, type(exc).__name__,
            )

        logger.info(
            f"Contact {contact_id} removed from campaign {campaign_id} "
            f"(cancelled {cancelled} active job(s))"
        )

        body = {"message": "Contact removed successfully", "cancelled_jobs": cancelled}
        if cancelled is None:
            body["warning"] = (
                "Queued calls for this contact could not be cancelled now. "
                "The contact is removed, so the dialler will not call it."
            )
        return body
        
    except HTTPException:
        raise
    except Exception as e:
        logger.error(f"Error removing contact {contact_id}: {e}")
        raise HTTPException(status_code=500, detail="Failed to remove contact")
