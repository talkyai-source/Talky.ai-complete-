"""
Campaign Service
Handles campaign business logic, extracted from API endpoints.

Responsibilities:
- Campaign lifecycle management (start, pause, stop)
- Job creation and queuing
- Priority calculation
- Status updates

Day 9+ refactoring: Business logic extracted from campaigns.py endpoints
"""
import asyncio
import os
import uuid
import logging
from datetime import datetime, timedelta, timezone
from typing import Literal, Optional, List, Dict, Any, Sequence
from dataclasses import dataclass

from app.core.postgres_adapter import Client
from app.core.db_utils import acquire_with_tenant

from app.domain.models.dialer_job import DialerJob, JobStatus
from app.domain.services.appsumo.messages import limit_code
from app.domain.services.queue_service import DialerQueueService

logger = logging.getLogger(__name__)

# Jobs dispatched between re-reads of the campaign's status (QA F6-04).
_DISPATCH_STATUS_CHECK_EVERY = 100

# D3-14: a start with more jobs than this answers once they are durable and
# queues them in a background task. Held here so the task is not collected.
_BACKGROUND_DISPATCHES: set = set()


def _inline_dispatch_max() -> int:
    try:
        return max(0, int(os.getenv("CAMPAIGN_START_INLINE_DISPATCH_MAX", "200")))
    except ValueError:
        return 200


@dataclass
class StartCampaignResult:
    """Result of starting a campaign"""
    success: bool
    message: str
    jobs_enqueued: int
    campaign_id: str
    queue_stats: Optional[Dict[str, Any]] = None
    error: Optional[str] = None
    # D3-14: jobs a large start is still queueing in the background.
    jobs_dispatching: int = 0
    # CONTACT_PERMISSION_DIAL_GATE: contacts left out because their list has no
    # confirmed permission to call (0 whenever the switch is off).
    jobs_withheld: int = 0
    # Contacts this start selected for dialling. 0 = nothing was selected.
    # ``jobs_enqueued`` cannot say that: a large start queues in the
    # background and a resume releases parked jobs, both with 0 there.
    # None = the result was built without it (unknown).
    leads_selected: Optional[int] = None


class CampaignError(Exception):
    """Base exception for campaign operations"""
    def __init__(self, message: str, status_code: int = 500):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


class CampaignNotFoundError(CampaignError):
    """Raised when campaign doesn't exist"""
    def __init__(self, campaign_id: str):
        super().__init__(f"Campaign {campaign_id} not found", status_code=404)


class CampaignStateError(CampaignError):
    """Raised when campaign is in invalid state for operation"""
    def __init__(self, message: str):
        super().__init__(message, status_code=400)


class CampaignDirectionError(CampaignStateError):
    """Raised when the inbound lifecycle owns the requested campaign."""

    def __init__(self, message: str = "Inbound campaign requires inbound lifecycle"):
        CampaignError.__init__(self, message, status_code=409)


# D3-17: the states pause and stop apply to. A paused campaign still holds
# queued calls, and stopping is how it ends without resuming. Delete passes
# from_statuses=None: it stops a campaign in any state before removing it.
PAUSABLE_STATUSES = ("running",)
STOPPABLE_STATUSES = ("running", "paused")


def campaign_phase(
    status: Optional[str], live_calls: Optional[int], awaiting_dispatch: Optional[int] = None,
) -> Optional[str]:
    """What a campaign is doing now, for display (D3-14, D3-15).

    A large Start answers before its jobs are queued (D3-14): while a running
    campaign still has jobs waiting to be queued the phase is "preparing".
    Stop and Pause write their status at once; the calls they hang up can take
    longer to end. While any are still live the phase is "stopping" or
    "pausing". The status column keeps its value (0088 has neither state).
    """
    if awaiting_dispatch and status == "running":
        return "preparing"
    if live_calls and status == "stopped":
        return "stopping"
    if live_calls and status == "paused":
        return "pausing"
    return status


def campaign_progress(
    status: Optional[str], live_calls: Optional[int], awaiting_dispatch: Optional[int],
) -> Dict[str, Any]:
    """The ``progress`` object of GET /campaigns/{id} and of every GET /campaigns row (D5-25).

    One builder for both, so the list and the detail can never disagree.
    """
    return {"live_calls": live_calls, "jobs_awaiting_dispatch": awaiting_dispatch,
            "phase": campaign_phase(status, live_calls, awaiting_dispatch)}


# Two statements for a whole page of campaigns (never one per campaign), each
# grouped by campaign: the detail's two counts (live calls, jobs a Start has not
# queued) for every id. calls: idx_calls_campaign_id / idx_calls_tenant_id;
# dialer_jobs: idx_dialer_jobs_queue (tenant_id, status, ...) serves the
# tenant+status prefix.
_LIST_LIVE_CALLS_SQL = """
    SELECT campaign_id, count(*) AS n FROM calls
     WHERE tenant_id = $1::uuid AND campaign_id = ANY($2::uuid[]) AND status = ANY($3::text[])
       AND is_test IS NOT TRUE
     GROUP BY campaign_id
"""
_LIST_AWAITING_JOBS_SQL = """
    SELECT campaign_id, count(*) AS n FROM dialer_jobs
     WHERE tenant_id = $1::uuid AND campaign_id = ANY($2::uuid[]) AND status = 'pending'
     GROUP BY campaign_id
"""


async def list_campaign_progress(
    pool, tenant_id: str, campaigns: Sequence[Dict[str, Any]], live_statuses: Sequence[str],
) -> Dict[str, Dict[str, Any]]:
    """``campaign_progress`` for every campaign of a list page, in two tenant-scoped statements.

    ``live_statuses`` is the stop sweep's own call-status set (the endpoint passes
    ``CAMPAIGN_LIVE_CALL_STATUSES``; a service does not import from the API layer).
    Raises on a failed read; the caller decides what the list shows then.
    """
    ids = [str(row["id"]) for row in campaigns if row.get("id")]
    if not ids:
        return {}
    async with acquire_with_tenant(pool, tenant_id) as conn:
        live_rows = await conn.fetch(_LIST_LIVE_CALLS_SQL, tenant_id, ids, list(live_statuses))
        awaiting_rows = await conn.fetch(_LIST_AWAITING_JOBS_SQL, tenant_id, ids)
    live = {str(r["campaign_id"]): int(r["n"] or 0) for r in live_rows}
    awaiting = {str(r["campaign_id"]): int(r["n"] or 0) for r in awaiting_rows}
    return {
        str(row["id"]): campaign_progress(
            row.get("status"), live.get(str(row["id"]), 0), awaiting.get(str(row["id"]), 0))
        for row in campaigns if row.get("id")
    }


# D5-26: nothing left means no job in the pipeline (this includes jobs deferred
# for the calling window and scheduled retries), no live call, no contact still
# pending/calling (new and permission-withheld contacts stay pending), and no
# voice callback still waiting to be released: a due callback is an
# assistant_actions row until the drain writes its dialer job. The status guard
# makes it a compare-and-set, so a pause or stop that landed first is kept.
_COMPLETE_IF_FINISHED_SQL = """
    UPDATE campaigns SET status = 'completed', completed_at = NOW(), updated_at = NOW()
     WHERE id = $1::uuid AND tenant_id = $2::uuid AND status = 'running' AND direction = 'outbound'
       AND NOT EXISTS (SELECT 1 FROM dialer_jobs
             WHERE campaign_id = $1::uuid AND tenant_id = $2::uuid AND status = ANY($3::text[]))
       AND NOT EXISTS (SELECT 1 FROM calls
             WHERE campaign_id = $1::uuid AND tenant_id = $2::uuid AND status = ANY($4::text[])
               AND is_test IS NOT TRUE)
       AND NOT EXISTS (SELECT 1 FROM leads
             WHERE campaign_id = $1::uuid AND tenant_id = $2::uuid AND status IN ('pending', 'calling'))
       AND NOT EXISTS (SELECT 1 FROM assistant_actions
             WHERE campaign_id = $1::uuid AND tenant_id = $2::uuid AND type = 'schedule_callback'
               AND triggered_by = 'voice' AND status = 'scheduled')
    RETURNING id
"""

# The stop sweep's own call-status set (telephony_bridge.CAMPAIGN_LIVE_CALL_STATUSES).
# Kept here because a service does not import from the API layer;
# tests/unit/test_day5_campaigns.py pins the two together.
_COMPLETION_LIVE_CALL_STATUSES = (
    "queued", "dialing", "ringing", "answered", "in_call", "initiated",
    "in_progress", "termination_pending",
)


async def complete_campaign_if_finished(conn, campaign_id: str, tenant_id: str) -> bool:
    """Move a running outbound campaign to ``completed`` when nothing is left (D5-26).

    One conditional UPDATE on the caller's connection. Call it inside the
    settlement transaction right after the campaign counters UPDATE: that
    statement row-locks the campaign, so two last calls ending together run it
    one after the other and exactly one changes the row. Returns True only when
    this call changed the row.
    """
    from app.domain.services.dialer.job_states import ACTIVE_STATUSES

    changed = await conn.fetchval(
        _COMPLETE_IF_FINISHED_SQL, str(campaign_id), str(tenant_id),
        list(ACTIVE_STATUSES), list(_COMPLETION_LIVE_CALL_STATUSES),
    )
    if changed is None:
        return False
    logger.info("campaign_completed campaign=%s", str(campaign_id)[:8])
    return True


def describe_legal_floor() -> Dict[str, Any]:
    """The legal calling-hours floor, read from the constants the dialer's gate uses (D5-29)."""
    from app.domain.services.dialer import legal_hours

    def clock(value) -> str:
        return value.strftime("%H:%M")

    start, end = legal_hours._EVERY_DAY[0]
    au_start, au_end = legal_hours._AUSTRALIA[0]
    return {
        "start": clock(start), "end": clock(end), "days": sorted(legal_hours._EVERY_DAY),
        "clock": "callee_local", "applies_with_call_anytime": True,
        "australia": {
            "start": clock(au_start), "end": clock(au_end), "days": sorted(
                day for day in legal_hours._AUSTRALIA if day != 5),
            "saturday_end": clock(legal_hours._AUSTRALIA[5][1]), "sunday": False,
        },
    }


class CampaignReadinessError(CampaignError):
    """The current outbound telephony route cannot safely start."""

    def __init__(self, readiness: dict):
        super().__init__(readiness["reason"], status_code=409)
        self.reason_code = readiness["reason_code"]


class CampaignPermissionCheckUnavailable(CampaignError):
    """Start could not read which contacts have a recorded permission to call.

    Retryable: nothing was queued and the campaign status was not changed.
    """

    MESSAGE = "The contacts' permission could not be checked. Nothing was queued; try again."

    def __init__(self) -> None:
        super().__init__(self.MESSAGE, status_code=503)


class CampaignDispatchError(CampaignError):
    """A durable dialer job could not be confirmed in the queue.

    ``jobs_enqueued`` counts Redis acknowledgements from this invocation.
    ``jobs_pending`` counts jobs not acknowledged by this invocation, which a
    later start must reconcile. It is an upper bound on live pending rows: a
    worker may already have moved some rows on. A lost Redis reply also leaves
    delivery unknown for that batch. These counts never promise zero delivery
    or pretend that the whole list was queued.
    """

    def __init__(
        self,
        message: str,
        *,
        jobs_enqueued: int = 0,
        jobs_pending: int = 0,
    ) -> None:
        super().__init__(message, status_code=503)
        self.jobs_enqueued = max(0, int(jobs_enqueued))
        self.jobs_pending = max(0, int(jobs_pending))


class CampaignService:
    """
    Domain service for campaign operations.

    Encapsulates all campaign business logic:
    - Starting/stopping campaigns
    - Job creation and priority calculation
    - Queue management

    Usage:
        service = CampaignService(db_client, queue_service)
        result = await service.start_campaign(campaign_id, tenant_id)
    """

    def __init__(
        self,
        db_client: Client,
        queue_service: Optional[DialerQueueService] = None
    ):
        """
        Initialize campaign service.

        Args:
            db_client: PostgreSQL client for database operations
            queue_service: Optional pre-configured queue service
        """
        self.db_client = db_client
        self._queue_service = queue_service
        self._owns_queue_service = queue_service is None

    # =========================================================================
    # Tenant scoping helper (defense-in-depth alongside Postgres RLS)
    # =========================================================================

    @staticmethod
    def _resolve_tenant_id(tenant_id: Optional[str]) -> Optional[str]:
        """Resolve the tenant to scope a query by.

        RLS (``app.current_tenant_id``, set per-query in
        ``app.core.postgres_adapter`` from this same context var) is the
        primary enforcement layer and already blocks cross-tenant rows at
        the database. The explicit ``.eq("tenant_id", ...)`` filters this
        helper enables are defense-in-depth on top of that — they also make
        the scoping unit-testable without a real Postgres/RLS instance.

        Prefers an explicitly-passed ``tenant_id`` (a caller that already
        knows/validated it); otherwise falls back to the per-request RLS
        context var so callers that don't thread tenant_id through (most of
        this file, and every one of its callers today) still get the same
        scoping RLS applies.

        Returns None when no tenant context exists at all (e.g. a genuine
        system/worker path with no authenticated request behind it) — in
        that case callers must skip the app-level filter and rely on RLS
        alone rather than force a filter that would silently match zero
        rows and break the caller.
        """
        if tenant_id:
            return str(tenant_id)
        try:
            from app.core.security.tenant_isolation import get_current_tenant_id
            return get_current_tenant_id()
        except Exception:
            return None

    async def _get_queue_service(self):
        """Get or create the dialer queue service.

        T2.2 — when `DIALER_QUEUE_BACKEND=streams`, returns the
        Redis Streams backend for new enqueues. The worker keeps
        using its own list-service instance so in-flight retries
        drain cleanly during cutover. Default behaviour is
        unchanged.
        """
        if self._queue_service is not None:
            return self._queue_service

        from app.domain.services.queue_factory import get_enqueue_service

        # If Redis is reachable via the container, hand it to the
        # factory so the streams backend can attach to the live pool.
        redis_client = None
        try:
            from app.core.container import get_container
            c = get_container()
            if c.is_initialized:
                redis_client = getattr(c, "redis", None)
        except Exception:
            pass

        self._queue_service = await get_enqueue_service(
            redis_client=redis_client,
        )
        return self._queue_service

    async def _cleanup_queue_service(self) -> None:
        """Close queue service if we own it."""
        if self._owns_queue_service and self._queue_service:
            await self._queue_service.close()
            self._queue_service = None

    # =========================================================================
    # Campaign Retrieval
    # =========================================================================

    async def get_campaign(
        self,
        campaign_id: str,
        tenant_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Get campaign by ID.

        ``tenant_id`` (explicit param, else the per-request RLS context var)
        is applied as an app-level filter alongside RLS — defense-in-depth
        so a cross-tenant campaign_id resolves to CampaignNotFoundError
        exactly like a missing row, never another tenant's data.

        Raises:
            CampaignNotFoundError: If campaign doesn't exist (or belongs to
                another tenant)
        """
        scoped_tenant = self._resolve_tenant_id(tenant_id)
        query = self.db_client.table("campaigns").select("*").eq("id", campaign_id)
        if scoped_tenant:
            query = query.eq("tenant_id", scoped_tenant)
        response = query.execute()
        if getattr(response, "error", None):
            raise CampaignError("Campaign lookup is unavailable", status_code=503)
        if not response.data:
            raise CampaignNotFoundError(campaign_id)
        return response.data[0]

    async def get_outbound_readiness(self, campaign_id: str, tenant_id: str) -> dict:
        """Read current telephony eligibility without enqueueing or probing carriers."""
        campaign = await self.get_campaign(campaign_id, tenant_id=tenant_id)
        return await self._evaluate_outbound_readiness(campaign, campaign_id, tenant_id)

    async def _evaluate_outbound_readiness(self, campaign: dict, campaign_id: str, tenant_id: str) -> dict:
        from app.domain.services.telephony.outbound_readiness import evaluate_outbound_readiness
        from app.domain.services.telephony.provider_availability import TelephonySelectionError

        if campaign.get("direction", "outbound") != "outbound":
            raise CampaignDirectionError()
        try:
            return await evaluate_outbound_readiness(
                getattr(self.db_client, "pool", None), tenant_id=str(tenant_id),
                campaign_id=str(campaign_id), campaign=campaign,
            )
        except TelephonySelectionError as exc:
            # Keep a temporary lookup failure typed across start_campaign's
            # CampaignError boundary instead of converting it to generic 500.
            raise CampaignError(exc.message, status_code=exc.status_code) from exc

    # =========================================================================
    # Start Campaign
    # =========================================================================

    async def start_campaign(
        self,
        campaign_id: str,
        tenant_id: Optional[str] = None,
        priority_override: Optional[int] = None,
        first_speaker: Optional[Literal["agent", "user"]] = None,
        list_id: Optional[str] = None,
        allow_running: bool = False,
        only_lead_ids: Optional[Sequence[str]] = None,
    ) -> StartCampaignResult:
        """
        Start a campaign - enqueue all pending leads as dialer jobs.

        Process:
        1. Validates the campaign exists and is in a valid state
        2. Fetches all leads with status='pending' for this campaign
        3. Creates DialerJob for each lead with priority handling
        4. Enqueues all jobs to Redis queue
        5. Stores job metadata in database
        6. Updates campaign status to 'running'

        Priority Logic:
        - Base priority from lead.priority (default 5)
        - High-value leads (is_high_value=true): +2 priority
        - Tags 'urgent' or 'appointment': +1 priority
        - Priority >= 8 goes to priority queue (processed first)

        Args:
            campaign_id: Campaign UUID
            tenant_id: Tenant ID (defaults to 'default-tenant')
            priority_override: Override priority for all jobs (1-10)

        Returns:
            StartCampaignResult with job counts and queue stats

        Raises:
            CampaignNotFoundError: If campaign doesn't exist
            CampaignStateError: If campaign is already running
        """
        try:
            # 0. Preserve the tenant scope requested at entry (may be None,
            # in which case get_campaign falls back to the RLS context var).
            # Used below for defense-in-depth filters — kept distinct from
            # the `tenant_id` local reassigned two lines down, which gets a
            # non-empty "default-tenant" fallback for job creation and must
            # never leak into a row filter (it wouldn't match a real DB row
            # and would silently zero out an update).
            scoping_tenant_id = tenant_id

            # 1. Validate campaign
            campaign = await self.get_campaign(campaign_id, tenant_id=scoping_tenant_id)
            requested_first_speaker = first_speaker
            saved_calling_config = campaign.get("calling_config")
            if first_speaker is None:
                first_speaker = (saved_calling_config.get("first_speaker", "agent")
                                 if isinstance(saved_calling_config, dict) else "agent")
            if first_speaker not in ("agent", "user"):
                raise CampaignError("Campaign first speaker must be agent or user", status_code=422)

            # Inbound configurations have their own readiness/activation
            # lifecycle.  They must never enqueue outbound dialer jobs even if
            # a stale client calls the legacy campaign start endpoint.
            if campaign.get("direction", "outbound") != "outbound":
                raise CampaignDirectionError(
                    "Inbound campaigns cannot be started by the outbound dialer"
                )

            # ``allow_running`` lets "call this list" enqueue a list's pending
            # leads even while the campaign is already running — the active-job
            # dedup below prevents double-dialing, so re-entry is safe.
            campaign_was_running = campaign.get("status") == "running"

            # A deleted campaign is gone (delete only sets status='deleted'): it
            # answers like an unknown id and nothing is written. "Call this list"
            # must not un-pause a paused campaign, which would release every
            # list's held jobs; the owner resumes first.
            if campaign.get("status") == "deleted":
                raise CampaignNotFoundError(campaign_id)
            if allow_running and campaign.get("status") == "paused":
                raise CampaignError(
                    "This campaign is paused. Resume it first, then call the list.",
                    status_code=409,
                )

            # A contact queued mid-run only adds work to a campaign that IS running as
            # this read sees it: a stop or completion that landed after the caller's
            # own check must never be turned back into "running" by an add. Nothing
            # has been written or queued yet.
            if only_lead_ids is not None and campaign.get("status") != "running":
                raise CampaignStateError("Campaign is not running")

            # The write that flips the campaign to running is a compare-and-set
            # against the status read here: of two overlapping starts exactly one
            # wins it, and the other is "already running" before it can dispatch
            # (QA F2-09). A campaign read as running has no transition to win (its
            # repeat Start only repairs the pending outbox) and allow_running
            # callers re-enter it on purpose, so both keep the plain write.
            observed_status = campaign.get("status")
            # ``allow_running`` on a campaign read as running is a compare-and-set
            # too (a contact added mid-run queues work this way): a Pause or Stop
            # that lands between the read and the write must not be turned back
            # into "running". The write is running -> running, so it costs nothing.
            start_from = (
                (observed_status,)
                if observed_status and (not campaign_was_running or allow_running)
                else None
            )
            if only_lead_ids is not None:
                start_from = ("running",)

            # 2. Resolve tenant_id
            tenant_id = tenant_id or campaign.get("tenant_id") or "default-tenant"

            # Reject before resetting leads or creating jobs. The bridge repeats
            # this same admission at originate time because health can change.
            readiness = await self._evaluate_outbound_readiness(campaign, campaign_id, str(tenant_id))
            if not readiness["ready"]:
                raise CampaignReadinessError(readiness)
            pool = getattr(self.db_client, "pool", None)
            if pool is not None and not campaign_was_running:
                from app.domain.services.appsumo.admission import refuse_full_start
                await refuse_full_start(pool, tenant_id, campaign_id)

            if requested_first_speaker is not None:
                from app.core.db_utils import acquire_with_tenant
                # Persist only this choice; an atomic JSON update preserves
                # concurrently edited schedule/trunk/pacing keys on resume.
                async with acquire_with_tenant(self.db_client.pool, str(tenant_id)) as conn:
                    saved = await conn.fetchval(
                        """UPDATE campaigns
                           SET calling_config = jsonb_set(COALESCE(calling_config, '{}'::jsonb),
                               '{first_speaker}', to_jsonb($3::text), true), updated_at = NOW()
                           WHERE id = $1::uuid AND tenant_id = $2::uuid AND direction = 'outbound'
                           RETURNING id""", str(campaign_id), str(tenant_id), first_speaker,
                    )
                if not saved:
                    raise CampaignDirectionError("Campaign changed; outbound start was refused")

            # 3. Get pending leads (optionally scoped to a single contact list)
            withheld_out: List[int] = []
            leads = await self._get_pending_leads(
                campaign_id, list_id=list_id, tenant_id=scoping_tenant_id,
                withheld_out=withheld_out, only_lead_ids=only_lead_ids,
            )

            # Contacts the permission check withheld ARE pending work: do not
            # mistake "nothing selected" for "nothing pending" and reset old
            # failed/skipped contacts below.
            if (not leads and list_id is None and not allow_running
                    and only_lead_ids is None and not sum(withheld_out)):
                # No pending/calling leads — reset failed/skipped leads so
                # a campaign restart actually retries them. Skipped for a
                # single-list dial: we never want a "call this list" to revive
                # other lists' failed leads. Skipped for ``allow_running`` too:
                # it only adds work to a campaign that is already running (a
                # contact added mid-run), and must never reopen finished ones.
                reset_count = await self._reset_leads_for_restart(
                    campaign_id, tenant_id=scoping_tenant_id
                )
                if reset_count > 0:
                    logger.info(
                        f"Campaign {campaign_id}: reset {reset_count} "
                        f"failed/skipped leads to pending for restart"
                    )
                    withheld_out = []
                    leads = await self._get_pending_leads(
                        campaign_id, tenant_id=scoping_tenant_id,
                        withheld_out=withheld_out,
                    )

            withheld_note = self._withheld_note(sum(withheld_out))

            if not leads:
                if campaign_was_running and not allow_running:
                    raise CampaignStateError("Campaign is already running")
                await self._update_campaign_status(
                    campaign_id, "running", tenant_id=scoping_tenant_id,
                    from_statuses=start_from,
                    stamp_started_at=not campaign_was_running,
                )
                return StartCampaignResult(
                    success=True,
                    message=f"Campaign {campaign_id} started (no pending leads)" + withheld_note,
                    jobs_enqueued=0,
                    campaign_id=campaign_id,
                    jobs_withheld=sum(withheld_out),
                    leads_selected=0,
                )

            # 4. Build the exact durable job set. PostgreSQL is the dispatch
            # authority: a Redis payload must never exist before its job row.
            # ``pending`` is the existing recoverable outbox state and
            # ``queued`` is written only after Redis acknowledges the payload.
            jobs_to_dispatch: List[DialerJob] = []
            jobs_data = []

            # Agent-name pool lives on the campaign — picked per-call so
            # a single campaign can rotate through up to 3 names. The
            # rotator itself is provider-agnostic (see
            # app.services.scripts.prompts.pick_agent_name).
            agent_names_pool: List[str] = []
            agent_name_genders: Dict[str, str] = {}
            script_cfg = campaign.get("script_config") if isinstance(campaign, dict) else None
            if isinstance(script_cfg, dict):
                raw_pool = script_cfg.get("agent_names") or []
                if isinstance(raw_pool, list):
                    agent_names_pool = [str(n).strip() for n in raw_pool if str(n).strip()]
                raw_genders = script_cfg.get("agent_name_genders") or {}
                if isinstance(raw_genders, dict):
                    agent_name_genders = {str(k): str(v) for k, v in raw_genders.items()}

            # Resolve the campaign voice's gender ONCE so each picked agent
            # name matches the voice (male voice → male name, etc.).
            voice_gender = None
            try:
                from app.domain.services.global_ai_config import resolve_voice_gender
                _campaign_voice = (
                    campaign.get("voice_id") if isinstance(campaign, dict) else None
                )
                voice_gender = resolve_voice_gender(_campaign_voice)
                # A campaign with no voice_id of its own SPEAKS WITH THE TENANT'S
                # voice, so resolve that one instead — otherwise voice_gender
                # stays None and the name is picked gender-blind, which is how a
                # male voice ended up introducing itself as "Sarah".
                if not _campaign_voice:
                    from app.domain.services.tenant_ai_config_resolver import (
                        get_tenant_ai_config_resolver,
                    )
                    _tenant_cfg = await get_tenant_ai_config_resolver().for_tenant_async(
                        str(tenant_id) if tenant_id else None
                    )
                    voice_gender = resolve_voice_gender(
                        getattr(_tenant_cfg, "tts_voice_id", None)
                    )
            except Exception as exc:
                logger.debug("voice gender resolve failed campaign=%s err=%s", campaign_id, exc)

            # De-dupe: never enqueue a second concurrent dial for a lead that
            # already has an active job. The unique index
            # uq_dialer_jobs_one_active_per_lead is the DB backstop; this
            # app-level pre-filter keeps the Redis queue + batch insert clean.
            from app.domain.services.dialer.job_states import ACTIVE_STATUSES
            active_jobs_by_lead: Dict[str, Dict[str, Any]] = {}
            try:
                lead_ids_all = [str(l["id"]) for l in leads]
                if lead_ids_all:
                    _dj_query = (
                        self.db_client.table("dialer_jobs")
                        .select("*")
                        .in_("lead_id", lead_ids_all)
                        .in_("status", list(ACTIVE_STATUSES))
                    )
                    # Defense-in-depth: `leads` is already tenant-scoped above
                    # so lead_ids_all can't contain another tenant's leads,
                    # but filter dialer_jobs by tenant too rather than trust
                    # that invariant transitively.
                    _dj_tenant = self._resolve_tenant_id(scoping_tenant_id)
                    if _dj_tenant:
                        _dj_query = _dj_query.eq("tenant_id", _dj_tenant)
                    res = _dj_query.execute()
                    if getattr(res, "error", None):
                        raise CampaignDispatchError(
                            "Active dialer jobs could not be verified"
                        )
                    active_jobs_by_lead = {
                        str(row["lead_id"]): dict(row)
                        for row in (getattr(res, "data", None) or [])
                    }
            except CampaignDispatchError:
                raise
            except Exception as exc:
                raise CampaignDispatchError(
                    "Active dialer jobs could not be verified"
                ) from exc

            skipped_active = 0
            recovery_only = campaign_was_running and not allow_running
            lost_job_ids = await self._find_lost_dispatched_jobs(
                list(active_jobs_by_lead.values()), str(tenant_id)
            )
            for lead in leads:
                active_job = active_jobs_by_lead.get(str(lead["id"]))
                if active_job is not None:
                    skipped_active += 1
                    if (
                        str(active_job.get("id")) in lost_job_ids
                        and await self._reopen_lost_job(active_job)
                    ):
                        active_job = {**active_job, "status": "pending"}
                    if str(active_job.get("status") or "") == "pending":
                        jobs_to_dispatch.append(
                            self._restore_pending_job(
                                active_job,
                                lead=lead,
                                first_speaker=first_speaker,
                                agent_names_pool=agent_names_pool,
                                agent_name_genders=agent_name_genders,
                                voice_gender=voice_gender,
                            )
                        )
                    continue
                if recovery_only:
                    # A normal second Start on a running campaign may repair
                    # its pending outbox, but it must not add new work. The
                    # contact-list path opts into adding work via allow_running.
                    continue
                job, job_record = self._create_job_for_lead(
                    campaign_id=campaign_id,
                    lead=lead,
                    tenant_id=tenant_id,
                    priority_override=priority_override,
                    first_speaker=first_speaker,
                    agent_names_pool=agent_names_pool,
                    agent_name_genders=agent_name_genders,
                    voice_gender=voice_gender,
                )
                jobs_to_dispatch.append(job)
                jobs_data.append(job_record)

            if skipped_active:
                logger.info(
                    "campaign %s: skipped %d lead(s) that already had an active job",
                    campaign_id, skipped_active,
                )

            if recovery_only and not jobs_to_dispatch:
                raise CampaignStateError("Campaign is already running")

            # 5. Commit every new row before making any Redis payload visible.
            # Exact returned IDs are load-bearing: adapter errors arrive in a
            # PostgREST-style response envelope rather than as exceptions.
            await self._store_jobs_batch(jobs_data)

            # 6. The worker re-checks campaign status as soon as it dequeues a
            # payload. Set running after the durable insert but before Redis so
            # it can neither observe a missing job row nor skip valid work as a
            # stopped campaign. A failed status write leaves only recoverable
            # ``pending`` rows and exposes no Redis payload. A start that is
            # REFUSED (the plan's limit, or a stop or delete that came first)
            # takes its own new rows back.
            try:
                if only_lead_ids is not None:
                    # A contact queued mid-run: the campaign's counters and its
                    # start time stay exactly as they are.
                    await self._update_campaign_status(
                        campaign_id, status="running", tenant_id=scoping_tenant_id,
                        stamp_started_at=False, from_statuses=start_from,
                    )
                elif list_id is None:
                    await self._update_campaign_status(
                        campaign_id,
                        status="running",
                        total_leads=self._restart_total_leads(campaign, len(leads)),
                        tenant_id=scoping_tenant_id,
                        stamp_started_at=not campaign.get("started_at"),
                        from_statuses=start_from,
                    )
                else:
                    await self._update_campaign_status(
                        campaign_id, status="running", tenant_id=scoping_tenant_id,
                        from_statuses=start_from,
                    )
            except Exception as refused:
                if isinstance(refused, (CampaignStateError, CampaignDirectionError)) or limit_code(refused):
                    await self._withdraw_refused_jobs(campaign_id, scoping_tenant_id, jobs_data)
                raise

            # 6b. A RESUME: the dialler parked this campaign's jobs for the long
            # pause delay. Make them due now so dialling restarts within seconds;
            # the worker's own resume poll is only the backstop. Never fails the
            # resume. Tenant-scoped; only the jobs the dialler itself parked for
            # the pause (failure_reason 'campaign_paused') move.
            if observed_status == "paused":
                try:
                    parked = (
                        self.db_client.table("dialer_jobs")
                        .select("id")
                        .eq("tenant_id", str(tenant_id))
                        .eq("campaign_id", str(campaign_id))
                        .eq("status", "retry_scheduled")
                        .eq("failure_reason", "campaign_paused")
                        .execute()
                    )
                    if getattr(parked, "error", None):
                        raise RuntimeError("parked jobs could not be read")
                    parked_ids = [str(r["id"]) for r in (getattr(parked, "data", None) or [])]
                    if parked_ids:
                        promote_queue = await self._get_queue_service()
                        try:
                            await promote_queue.promote_campaign_parked_jobs(
                                str(tenant_id), str(campaign_id), parked_ids
                            )
                        finally:
                            await self._cleanup_queue_service()
                except Exception as exc:  # noqa: BLE001 - the worker poll is the backstop
                    logger.warning(
                        "resume: parked jobs of campaign %s not promoted (%s)",
                        campaign_id, type(exc).__name__,
                    )

            # A contact added mid-run (running, no list) is queued without
            # skipping the campaign's own pacing gap; "call this list" and a
            # plain Start keep resetting it.
            reset_gap = not (allow_running and campaign_was_running and list_id is None)

            # 7a. D3-14: a large start answers now. Every job is already a
            # durable 'pending' row and the campaign is 'running', so the
            # campaign reads "preparing" until they are queued, and a repeat
            # Start replays any the background task could not queue.
            if len(jobs_to_dispatch) > _inline_dispatch_max():
                task = asyncio.create_task(
                    self._dispatch_in_background(
                        campaign_id, jobs_to_dispatch, reset_gap=reset_gap)
                )
                _BACKGROUND_DISPATCHES.add(task)
                task.add_done_callback(_BACKGROUND_DISPATCHES.discard)
                logger.info(
                    "Campaign %s started; queueing %d jobs in the background",
                    campaign_id, len(jobs_to_dispatch),
                )
                return StartCampaignResult(
                    success=True,
                    message=(
                        f"Campaign {campaign_id} started; "
                        f"{len(jobs_to_dispatch)} calls are being queued"
                        + withheld_note
                    ),
                    jobs_enqueued=0,
                    campaign_id=campaign_id,
                    jobs_dispatching=len(jobs_to_dispatch),
                    jobs_withheld=sum(withheld_out),
                    leads_selected=len(leads),
                )

            # 7. Dispatch the durable outbox. A false enqueue result is a real
            # failure, not a log line; rows that did not reach ``queued`` stay
            # pending so this same endpoint can reconcile them on retry.
            queue_service = await self._get_queue_service()
            try:
                if reset_gap:
                    await self._reset_gap_clock(queue_service, campaign_id)

                jobs_created = await self._dispatch_durable_jobs(
                    queue_service,
                    jobs_to_dispatch,
                )
                stats = await queue_service.get_queue_stats()
            finally:
                await self._cleanup_queue_service()

            logger.info(f"Campaign {campaign_id} started with {jobs_created} jobs")

            return StartCampaignResult(
                success=True,
                message=f"Campaign {campaign_id} started" + withheld_note,
                jobs_enqueued=jobs_created,
                campaign_id=campaign_id,
                queue_stats=stats,
                jobs_withheld=sum(withheld_out),
                leads_selected=len(leads),
            )

        except CampaignError:
            raise
        except Exception as e:
            logger.error(f"Error starting campaign {campaign_id}: {e}")
            # The detail is in the log line above. A CampaignError's message can reach
            # a customer (the Salesforce callback returns it), so it carries none.
            raise CampaignError("Failed to start campaign") from e

    @staticmethod
    def _withheld_note(count: int) -> str:
        """Plain-words suffix for the Start message; empty when nothing was withheld."""
        if count <= 0:
            return ""
        who = "1 contact was" if count == 1 else f"{count} contacts were"
        its = "its" if count == 1 else "their"
        return (
            f" {who} not queued because no permission to call is recorded for "
            f"{its} list. Confirm permission on the contact list; while the "
            "campaign runs, they are then queued straight away."
        )

    @staticmethod
    async def _reset_gap_clock(queue_service, campaign_id: str) -> None:
        try:
            _redis = getattr(queue_service, "_redis", None)
            if _redis is not None:
                await _redis.delete(f"dialer:last_dial:{campaign_id}")
        except Exception as _gap_exc:
            logger.debug("start_campaign: gap-clock reset failed: %s", _gap_exc)

    async def _dispatch_in_background(
        self, campaign_id: str, jobs: List[DialerJob], reset_gap: bool = True,
    ) -> None:
        """D3-14: the same durable dispatch as an inline start, after answering.

        A failure (or a process restart) leaves the rest 'pending'; the
        campaign keeps reading "preparing" and a repeat Start replays them.
        """
        try:
            queue_service = await self._get_queue_service()
            try:
                if reset_gap:
                    await self._reset_gap_clock(queue_service, campaign_id)
                queued = await self._dispatch_durable_jobs(queue_service, jobs)
            finally:
                await self._cleanup_queue_service()
            logger.info(
                "campaign_background_dispatch_done campaign=%s queued=%d of %d",
                campaign_id, queued, len(jobs),
            )
        except asyncio.CancelledError:
            logger.warning(
                "campaign_background_dispatch_cancelled campaign=%s jobs=%d; "
                "unqueued jobs stay pending until Start is pressed again",
                campaign_id, len(jobs),
            )
            raise
        except Exception as exc:
            logger.error(
                "campaign_background_dispatch_failed campaign=%s jobs=%d error=%s; "
                "unqueued jobs stay pending until Start is pressed again",
                campaign_id, len(jobs), exc,
            )

    # =========================================================================
    # Pause Campaign
    # =========================================================================

    @staticmethod
    def _require_lifecycle_status(campaign: Dict[str, Any], from_statuses, done: str) -> None:
        """D3-17: refuse pause/stop for a campaign not in a state it applies to."""
        status = campaign.get("status")
        if from_statuses is not None and status not in from_statuses:
            raise CampaignStateError(
                f"Only a {' or '.join(from_statuses)} campaign can be {done}; "
                f"this campaign is {status or 'in an unknown state'}."
            )

    async def _refuse_lost_update(self, campaign_id, tenant_id, from_statuses, done, direction_message):
        """The guarded UPDATE matched no row: say whether the state or the
        direction changed since the read."""
        if from_statuses is not None:
            current = await self.get_campaign(campaign_id, tenant_id=tenant_id)
            if current.get("direction", "outbound") == "outbound":
                self._require_lifecycle_status(current, from_statuses, done)
        raise CampaignDirectionError(direction_message)

    async def pause_campaign(
        self,
        campaign_id: str,
        tenant_id: Optional[str] = None,
        from_statuses=PAUSABLE_STATUSES,
    ) -> Dict[str, Any]:
        """Pause a campaign.

        Sets status='paused' (so the dialer stops dequeuing new jobs — it
        re-checks status before originate) AND hangs up calls already in flight.
        Pending jobs are intentionally LEFT queued so a later resume continues
        where it left off; only the live calls are dropped. Without the hangup
        sweep, "Pause" looked like a no-op for 30-60s while ringing/connected
        calls kept running.

        ``tenant_id`` is applied to the UPDATE as defense-in-depth alongside
        RLS (see ``_resolve_tenant_id``); it's the same value ``get_campaign``
        just validated the row against, so a successful get_campaign here
        guarantees the filtered UPDATE below matches that same row.
        """
        # Validate exists (and belongs to this tenant). Inbound campaigns have
        # a separate, versioned lifecycle with readiness and assignment audits;
        # no internal caller may bypass it through this legacy outbound service.
        campaign = await self.get_campaign(campaign_id, tenant_id=tenant_id)
        if campaign.get("direction", "outbound") != "outbound":
            raise CampaignDirectionError(
                "Inbound campaigns cannot be paused by the outbound dialer"
            )
        self._require_lifecycle_status(campaign, from_statuses, "paused")

        scoped_tenant = self._resolve_tenant_id(tenant_id)
        query = self.db_client.table("campaigns").update({
            "status": "paused"
        }).eq("id", campaign_id)
        if scoped_tenant:
            query = query.eq("tenant_id", scoped_tenant)
        if from_statuses is not None:
            query = query.in_("status", list(from_statuses))
        response = query.eq("direction", "outbound").execute()
        if getattr(response, "error", None):
            raise CampaignError("Failed to pause campaign")
        if not getattr(response, "data", None):
            await self._refuse_lost_update(
                campaign_id, tenant_id, from_statuses, "paused",
                "Campaign direction changed; outbound pause was refused",
            )

        # Hang up live calls now. The campaign state is already paused, but
        # provider cleanup has its own explicit outcome: a partial/failed
        # sweep is returned to the operator and retained as
        # ``termination_pending`` for watchdog retries.
        termination: Dict[str, Any] = {
            "status": "lookup_failed",
            "total_selected": 0,
            "requested": 0,
            "attempted": 0,
            "confirmed": 0,
            "deferred": 0,
            "unconfirmed": 0,
            "missing_identity": 0,
            "reasons": {},
            "lookup_error": "termination_sweep_unavailable",
        }
        try:
            from app.api.v1.endpoints.telephony_bridge import (
                hangup_calls_for_campaign,
            )
            termination = await hangup_calls_for_campaign(
                campaign_id, tenant_id=scoped_tenant or campaign.get("tenant_id"),
            )
        except Exception as exc:
            logger.warning("pause_campaign hangup sweep failed: %s", exc)

        logger.info(
            "Campaign %s paused (termination_status=%s selected=%s "
            "requested=%s confirmed=%s deferred=%s)",
            campaign_id,
            termination.get("status"),
            termination.get("total_selected", 0),
            termination.get("requested", termination.get("attempted", 0)),
            termination.get("confirmed", 0),
            termination.get("deferred", termination.get("unconfirmed", 0)),
        )
        result = dict(response.data[0])
        result["termination_summary"] = termination
        return result

    # =========================================================================
    # Stop Campaign
    # =========================================================================

    async def stop_campaign(
        self,
        campaign_id: str,
        clear_queue: bool = False,
        tenant_id: Optional[str] = None,
        from_statuses=STOPPABLE_STATUSES,
    ) -> Dict[str, Any]:
        """
        Stop a campaign completely.

        Args:
            campaign_id: Campaign UUID
            clear_queue: If True, mark pending jobs as skipped
            tenant_id: Applied to the UPDATE as defense-in-depth alongside
                RLS (see ``_resolve_tenant_id``); same value get_campaign
                just validated the row against.
            from_statuses: states stop applies to (D3-17); None = any state
                (delete stops whatever it removes).
        """
        # Validate exists (and belongs to this tenant). See pause_campaign for
        # why direction is checked again at the domain boundary.
        campaign = await self.get_campaign(campaign_id, tenant_id=tenant_id)
        if campaign.get("direction", "outbound") != "outbound":
            raise CampaignDirectionError(
                "Inbound campaigns cannot be stopped by the outbound dialer"
            )
        self._require_lifecycle_status(campaign, from_statuses, "stopped")

        scoped_tenant = self._resolve_tenant_id(tenant_id)
        # Update campaign status
        query = self.db_client.table("campaigns").update({
            "status": "stopped",
            "completed_at": datetime.utcnow().isoformat()
        }).eq("id", campaign_id)
        if scoped_tenant:
            query = query.eq("tenant_id", scoped_tenant)
        if from_statuses is not None:
            query = query.in_("status", list(from_statuses))
        response = query.eq("direction", "outbound").execute()
        if getattr(response, "error", None):
            raise CampaignError("Failed to stop campaign")
        if not getattr(response, "data", None):
            await self._refuse_lost_update(
                campaign_id, tenant_id, from_statuses, "stopped",
                "Campaign direction changed; outbound stop was refused",
            )

        # Cancel only queued/not-yet-originated work immediately. Jobs already
        # processing/calling remain non-terminal until the PBX sweep below has
        # proved every leg absent and normal CallService settlement completes;
        # cancelling them here would release logical ownership before proof.
        from app.domain.services.dialer.job_lifecycle import (
            cancel_active_jobs_for_campaign,
            REASON_CAMPAIGN_STOPPED,
        )

        # Leads whose next attempt is a scheduled retry sit in status 'called'.
        # Cancelling that retry job below would strand them: neither Start's
        # pending/calling selection nor the failed/skipped reset picks 'called'
        # up. Snapshot them first, hand them back to 'pending' after the cancel.
        retry_lead_ids = self._leads_awaiting_retry(campaign_id, scoped_tenant)
        try:
            cleared_jobs = cancel_active_jobs_for_campaign(
                self.db_client, campaign_id, reason=REASON_CAMPAIGN_STOPPED,
            )
        except Exception as exc:
            cleared_jobs = None
            logger.error(
                "stop_campaign: queued jobs not cancelled campaign=%s error_type=%s",
                campaign_id, type(exc).__name__,
            )
        self._release_leads_to_pending(retry_lead_ids, campaign_id, scoped_tenant)
        # Drain the Redis queue too so jobs already dequeued into Redis don't
        # get processed after the stop. Best-effort — never block the stop.
        try:
            queue_service = await self._get_queue_service()
            await queue_service.clear_campaign_jobs(campaign_id)
            await self._cleanup_queue_service()
        except Exception as exc:
            logger.warning("stop_campaign: Redis queue clear failed: %s", exc)

        # Always hang up live calls for the campaign, regardless of whether
        # the operator chose to clear the pending queue. Stop = stop now,
        # not "stop after the in-flight calls finish on their own."
        # A hangup failure does not roll back the stopped state, but it is not
        # hidden: callers receive an explicit partial/lookup-failed summary.
        termination: Dict[str, Any] = {
            "status": "lookup_failed",
            "total_selected": 0,
            "requested": 0,
            "attempted": 0,
            "confirmed": 0,
            "deferred": 0,
            "unconfirmed": 0,
            "missing_identity": 0,
            "reasons": {},
            "lookup_error": "termination_sweep_unavailable",
        }
        try:
            from app.api.v1.endpoints.telephony_bridge import (
                hangup_calls_for_campaign,
            )
            termination = await hangup_calls_for_campaign(
                campaign_id, tenant_id=scoped_tenant or campaign.get("tenant_id"),
            )
        except Exception as exc:
            logger.warning("stop_campaign hangup sweep failed: %s", exc)

        logger.info(
            "Campaign %s stopped (clear_queue=%s, cleared_jobs=%s, "
            "termination_status=%s, selected=%s, requested=%s, "
            "confirmed=%s, deferred=%s)",
            campaign_id,
            clear_queue,
            cleared_jobs,
            termination.get("status"),
            termination.get("total_selected", 0),
            termination.get("requested", termination.get("attempted", 0)),
            termination.get("confirmed", 0),
            termination.get("deferred", termination.get("unconfirmed", 0)),
        )
        result = dict(response.data[0])
        result["termination_summary"] = termination
        return result

    # =========================================================================
    # Private Helpers
    # =========================================================================

    def _leads_awaiting_retry(
        self, campaign_id: str, scoped_tenant: Optional[str]
    ) -> List[str]:
        """Lead ids whose only pending work is a ``retry_scheduled`` job.

        Best-effort: a failed read must never block a stop.
        """
        try:
            query = (
                self.db_client.table("dialer_jobs")
                .select("lead_id")
                .eq("campaign_id", str(campaign_id))
                .in_("status", ["retry_scheduled"])
            )
            if scoped_tenant:
                query = query.eq("tenant_id", scoped_tenant)
            res = query.execute()
            return [
                str(r["lead_id"])
                for r in (getattr(res, "data", None) or [])
                if r.get("lead_id")
            ]
        except Exception as exc:  # noqa: BLE001
            logger.warning("stop_campaign: retry-lead snapshot failed: %s", exc)
            return []

    def _release_leads_to_pending(
        self, lead_ids: List[str], campaign_id: str, scoped_tenant: Optional[str]
    ) -> None:
        """Return leads whose retry job was cancelled to 'pending' so a later
        Start re-dispatches them. Only 'called' rows move: a lead that turned
        dnc / deleted / completed meanwhile is never resurrected."""
        if not lead_ids:
            return
        try:
            query = (
                self.db_client.table("leads")
                .update({"status": "pending"})
                .eq("campaign_id", str(campaign_id))
                .eq("status", "called")
                .in_("id", list(lead_ids))
            )
            if scoped_tenant:
                query = query.eq("tenant_id", scoped_tenant)
            query.execute()
        except Exception as exc:  # noqa: BLE001
            logger.warning("stop_campaign: releasing retry leads failed: %s", exc)

    @staticmethod
    def _restart_total_leads(campaign: Dict[str, Any], remaining: int) -> int:
        """total_leads on a (re)start = leads still to dial + leads already
        finished, so a resumed campaign never reads 150% progress."""
        finished = int(campaign.get("calls_completed") or 0) + int(
            campaign.get("calls_failed") or 0
        )
        return remaining + finished

    def _inactive_list_ids(self, campaign_id: str, tenant_id: Optional[str] = None) -> set:
        """Return the set of contact_list ids that are toggled OFF for this
        campaign.

        Leads whose ``list_id`` is in this set must NOT be dialed. Leads with
        list_id NULL (Ungrouped) or pointing at an active list are always
        eligible. Fail-safe: on ANY error (table missing, query failure) we
        return an empty set so the dialer keeps calling rather than silently
        going dark — an over-inclusive dial is far less harmful than a
        campaign that stops dead.

        ``tenant_id`` filter mirrors the ``contact_lists_tenant_isolation``
        RLS policy exactly (strict equality, no NULL bypass) — defense in
        depth, not a behavior change versus RLS alone.
        """
        try:
            query = (
                self.db_client.table("contact_lists")
                .select("id, is_active")
                .eq("campaign_id", campaign_id)
                .eq("is_active", False)
            )
            scoped_tenant = self._resolve_tenant_id(tenant_id)
            if scoped_tenant:
                query = query.eq("tenant_id", scoped_tenant)
            resp = query.execute()
            return {str(r["id"]) for r in (getattr(resp, "data", None) or [])}
        except Exception as exc:  # noqa: BLE001 — never let this stop dialing
            logger.warning(
                "active-list filter lookup failed for campaign %s (including all "
                "leads as fail-safe): %s",
                campaign_id, exc,
            )
            return set()

    async def _get_pending_leads(
        self,
        campaign_id: str,
        list_id: Optional[str] = None,
        tenant_id: Optional[str] = None,
        withheld_out: Optional[List[int]] = None,
        only_lead_ids: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """Get all pending leads for a campaign, ordered by priority.

        ``only_lead_ids`` (default None = every pending lead) narrows the selection
        to those lead ids, still inside this campaign and tenant.

        ``withheld_out``: optional list that receives ONE int, the number of
        leads CONTACT_PERMISSION_DIAL_GATE withheld (nothing is appended when
        the switch is off). The return value is the same either way.
        Also includes leads stuck at 'calling' from a previous crashed run.

        Leads belonging to an INACTIVE contact list are excluded (the core of
        the list on/off toggle). Leads with list_id NULL or an active list are
        kept. When ``list_id`` is provided the result is additionally scoped to
        that single list ("call this list").

        Leads the customer flagged ``do_not_call`` are excluded here, at the
        selection boundary, so they are never enqueued at all — and so
        ``start_campaign``'s ``total_leads`` denominator counts only leads the
        campaign will actually attempt (the same treatment an inactive list's
        leads already get, rather than enqueuing them and recording a
        pseudo-outcome). ``leads.do_not_call`` is the per-contact suppression
        flag from migration 0020; it is ADDITIVE to the tenant DNC *list*
        (``dnc_entries``, keyed by normalised phone number and enforced by
        CallGuard) and never a replacement for it. CallGuard re-checks the
        flag at dial time so an older queue entry can't slip past this.

        ``IS NOT TRUE`` — not ``COALESCE(do_not_call, false) = false`` — so a
        NULL reads as "not flagged" while the predicate stays on the bare
        column and the partial index ``idx_leads_do_not_call`` remains usable.

        ``tenant_id`` is applied as an app-level filter alongside RLS
        (defense-in-depth).
        """
        scoped_tenant = self._resolve_tenant_id(tenant_id)
        query = self.db_client.table("leads").select("*")\
            .eq("campaign_id", campaign_id)\
            .in_("status", ["pending", "calling"])\
            .is_("do_not_call", "NOT TRUE")
        if scoped_tenant:
            query = query.eq("tenant_id", scoped_tenant)
        if list_id is not None:
            query = query.eq("list_id", list_id)
        if only_lead_ids is not None:
            query = query.in_("id", [str(i) for i in only_lead_ids])
        response = query.order("priority", desc=True)\
            .order("created_at")\
            .execute()
        leads = response.data or []

        # The do_not_call exclusion above produces no job, no call row and no
        # outcome — by design. Count what it suppressed so the decision is
        # auditable instead of invisible. Best-effort: a failed count must
        # never stop a campaign starting. ``IS TRUE`` matches the partial
        # index idx_leads_do_not_call exactly; ``limit(1)`` keeps the exact
        # COUNT(*) while transferring no rows.
        try:
            supp_query = self.db_client.table("leads")\
                .select("id", count="exact")\
                .eq("campaign_id", campaign_id)\
                .in_("status", ["pending", "calling"])\
                .is_("do_not_call", "TRUE")\
                .limit(1)
            if scoped_tenant:
                supp_query = supp_query.eq("tenant_id", scoped_tenant)
            if list_id is not None:
                supp_query = supp_query.eq("list_id", list_id)
            supp_resp = supp_query.execute()
            suppressed = getattr(supp_resp, "count", None)
            if suppressed is None:
                suppressed = len(getattr(supp_resp, "data", None) or [])
            if suppressed:
                logger.info(
                    "campaign %s: suppressed %d lead(s) flagged do_not_call "
                    "(not enqueued, not counted as an outcome)",
                    campaign_id, suppressed,
                )
        except Exception as exc:  # noqa: BLE001 — observability only
            logger.debug(
                "do_not_call suppression count failed for campaign %s: %s",
                campaign_id, exc,
            )

        # Exclude leads whose list is toggled off. Skipped entirely when a
        # single list was requested (that list is being explicitly dialed).
        if list_id is None:
            inactive = self._inactive_list_ids(campaign_id, tenant_id=tenant_id)
            if inactive:
                leads = [
                    l for l in leads
                    if str(l.get("list_id")) not in inactive or l.get("list_id") is None
                ]

        # CONTACT_PERMISSION_DIAL_GATE (off by default): only contacts of a
        # confirmed list are selected. Applies to a single-list dial too.
        return self._only_confirmed_list_leads(
            leads, campaign_id, scoped_tenant, withheld_out
        )

    def _only_confirmed_list_leads(
        self,
        leads: List[Dict[str, Any]],
        campaign_id: str,
        scoped_tenant: Optional[str],
        withheld_out: Optional[List[int]] = None,
    ) -> List[Dict[str, Any]]:
        """With ``CONTACT_PERMISSION_DIAL_GATE`` on, keep only leads whose list
        has ``consent_confirmed_at`` set; a lead with no list is not confirmed.

        Skipped leads are not queued and not written: they stay pending and are
        queued as soon as permission is recorded on their list while the
        campaign runs (or at its next start).
        Unlike the inactive-list lookup this does not guess: if the confirmation
        cannot be read, Start is refused with a retryable 503 (nothing queued,
        status unchanged) instead of reporting every contact as lacking
        permission. The
        match is on (list id, tenant) so another tenant's list with the same id
        never confirms this tenant's contact.
        """
        from app.domain.services.dialer.permission_gate import (
            contact_permission_dial_gate_mode,
            log_start_decision,
        )

        mode = contact_permission_dial_gate_mode()
        if mode == "off":
            return leads
        list_ids = sorted({str(l["list_id"]) for l in leads if l.get("list_id")})
        confirmed: set = set()
        if list_ids:
            try:
                query = (
                    self.db_client.table("contact_lists")
                    .select("id, tenant_id, consent_confirmed_at")
                    .in_("id", list_ids)
                )
                if scoped_tenant:
                    query = query.eq("tenant_id", scoped_tenant)
                resp = query.execute()
                # The database layer answers most failures with an error
                # result (data=None, error=<text>) and does not raise.
                # That is a failed read too, never "no list is confirmed".
                if getattr(resp, "error", None) is not None:
                    raise RuntimeError("contact_lists permission read returned an error")
                confirmed = {
                    (str(r["id"]), str(r.get("tenant_id") or scoped_tenant))
                    for r in (getattr(resp, "data", None) or [])
                    if r.get("consent_confirmed_at")
                }
            except Exception as exc:  # noqa: BLE001 — see docstring
                log_start_decision(
                    campaign_id, scoped_tenant, mode, len(leads), len(leads), False,
                )
                if mode == "warn":
                    logger.warning(
                        "permission-confirmation lookup failed for campaign %s "
                        "(warn mode: selecting every lead): %s", campaign_id, exc,
                    )
                    return leads
                # At Start a failed read is not "no permission": refuse so the
                # customer can retry. The dial-time check stays fail-closed.
                logger.error(
                    "permission-confirmation lookup failed for campaign %s "
                    "(start refused, nothing queued): %s",
                    campaign_id, type(exc).__name__,
                )
                raise CampaignPermissionCheckUnavailable() from exc
        kept = [
            l for l in leads
            if l.get("list_id")
            and (str(l["list_id"]), str(l.get("tenant_id") or scoped_tenant)) in confirmed
        ]
        without = len(leads) - len(kept)
        log_start_decision(campaign_id, scoped_tenant, mode, len(leads), without, True)
        if mode == "warn":
            # Nothing is withheld in warn mode: the count above is all it does.
            return leads
        if withheld_out is not None:
            withheld_out.append(without)
        if without:
            logger.info(
                "campaign %s: skipped %d lead(s) whose list has no calling-permission "
                "confirmation (not enqueued, still pending)",
                campaign_id, without,
            )
        return kept

    async def _reset_leads_for_restart(
        self, campaign_id: str, tenant_id: Optional[str] = None
    ) -> int:
        """Reset failed/skipped/calling leads to pending so a campaign restart retries them.

        ``tenant_id`` is applied to the UPDATE as defense-in-depth alongside
        RLS (see ``_resolve_tenant_id``).
        """
        scoped_tenant = self._resolve_tenant_id(tenant_id)
        query = self.db_client.table("leads").update({
            "status": "pending",
            "last_called_at": None,
        }).eq("campaign_id", campaign_id)\
          .in_("status", ["failed", "skipped", "calling"])
        if scoped_tenant:
            query = query.eq("tenant_id", scoped_tenant)
        response = query.execute()
        return len(response.data) if response.data else 0

    def _calculate_priority(
        self,
        lead: Dict[str, Any],
        priority_override: Optional[int] = None
    ) -> int:
        """
        Calculate job priority based on lead attributes.

        Priority Logic:
        - Base priority from lead.priority (default 5)
        - High-value leads: +2 priority
        - Urgent tags: +1 priority
        - Capped at 10
        """
        if priority_override is not None:
            return min(max(priority_override, 1), 10)

        base_priority = lead.get("priority", 5)

        # High-value boost
        if lead.get("is_high_value"):
            base_priority += 2

        # Urgent tag boost
        lead_tags = lead.get("tags", []) or []
        if any(tag in lead_tags for tag in ["urgent", "appointment", "reminder"]):
            base_priority += 1

        return min(base_priority, 10)

    def _create_job_for_lead(
        self,
        campaign_id: str,
        lead: Dict[str, Any],
        tenant_id: str,
        priority_override: Optional[int] = None,
        first_speaker: Literal["agent", "user"] = "agent",
        agent_names_pool: Optional[List[str]] = None,
        agent_name_genders: Optional[Dict[str, str]] = None,
        voice_gender: Optional[str] = None,
    ) -> tuple:
        """
        Create a DialerJob and database record for a lead.

        Returns:
            Tuple of (DialerJob, dict for database insert)
        """
        job_id = str(uuid.uuid4())
        priority = self._calculate_priority(lead, priority_override)
        now = datetime.utcnow()

        lead_id = str(lead["id"])
        tenant_id_str = str(tenant_id)
        phone_number = str(lead["phone_number"])

        # Lead identity for the "who you're calling" prompt block. Company
        # lives in the lead's custom_fields JSONB (written by bulk_ingest).
        # All best-effort: a missing name/company just yields a blind dial.
        lead_first_name = (lead.get("first_name") or None)
        lead_last_name = (lead.get("last_name") or None)
        _custom = lead.get("custom_fields") or {}
        lead_company = None
        if isinstance(_custom, dict):
            lead_company = (_custom.get("company") or None)

        # Pick an agent name from the campaign pool — stays stable for
        # the whole call. Fall back to None (legacy campaigns) so the
        # session config can use its own default pool.
        agent_name: Optional[str] = None
        if agent_names_pool:
            try:
                from app.services.scripts.prompts import pick_agent_name_for_voice
                # Seed on lead_id so a retried/re-created job for the same lead
                # keeps the same agent name instead of re-rolling.
                agent_name = pick_agent_name_for_voice(
                    agent_names_pool, agent_name_genders, voice_gender,
                    seed=lead_id,
                )
            except Exception as exc:
                logger.warning(
                    "agent_name_pick_failed campaign=%s pool=%s err=%s",
                    campaign_id, agent_names_pool, exc,
                )

        job = DialerJob(
            job_id=job_id,
            campaign_id=str(campaign_id),
            lead_id=lead_id,
            tenant_id=tenant_id_str,
            phone_number=phone_number,
            priority=priority,
            status=JobStatus.PENDING,
            attempt_number=1,
            scheduled_at=now,
            created_at=now,
            first_speaker=first_speaker,
            agent_name=agent_name,
            lead_first_name=lead_first_name,
            lead_last_name=lead_last_name,
            lead_company=lead_company,
        )

        job_record = {
            "id": job_id,
            "campaign_id": str(campaign_id),
            "lead_id": lead_id,
            "tenant_id": tenant_id_str,
            "phone_number": phone_number,
            "priority": priority,
            "status": "pending",
            "attempt_number": 1,
            "scheduled_at": now.isoformat(),
            "created_at": now.isoformat()
        }

        return job, job_record

    # A queued job's payload can vanish from Redis (restart/flush, racing queue
    # rewrite) while its row keeps the lead's one-active-job slot. Margins keep
    # a payload that is merely mid-hop between Redis structures out of scope.
    _LOST_QUEUED_MIN_AGE = timedelta(minutes=5)
    _LOST_RETRY_OVERDUE = timedelta(minutes=15)
    _LIVE_CALL_STATUSES = (
        "initiated", "dialing", "ringing", "answered", "in_call", "in_progress",
        "termination_pending",
    )

    @staticmethod
    def _as_utc(value: Any) -> Optional[datetime]:
        if isinstance(value, str):
            try:
                value = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        if not isinstance(value, datetime):
            return None
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)

    async def _find_lost_dispatched_jobs(
        self, rows: List[Dict[str, Any]], tenant_id: str
    ) -> set:
        """Ids of ``queued``/overdue ``retry_scheduled`` rows provably absent
        from Redis and without a live call. Any uncertainty returns nothing."""
        now = datetime.now(timezone.utc)
        candidates: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            status = str(row.get("status") or "")
            if status == "queued":
                stamp = self._as_utc(row.get("updated_at")) or self._as_utc(row.get("created_at"))
                if stamp is None or now - stamp >= self._LOST_QUEUED_MIN_AGE:
                    candidates[str(row["id"])] = row
            elif status == "retry_scheduled":
                due = self._as_utc(row.get("scheduled_at"))
                if due is not None and now - due >= self._LOST_RETRY_OVERDUE:
                    candidates[str(row["id"])] = row
        if not candidates:
            return set()
        try:
            queue_service = await self._get_queue_service()
            try:
                finder = getattr(queue_service, "find_present_job_ids", None)
                if finder is None:
                    return set()
                present = await finder(tenant_id, list(candidates))
            finally:
                await self._cleanup_queue_service()
            if present is None:
                return set()
            absent = set(candidates) - {str(p) for p in present}
            if not absent:
                return set()
            res = (
                self.db_client.table("calls")
                .select("dialer_job_id")
                .in_("dialer_job_id", list(absent))
                .in_("status", list(self._LIVE_CALL_STATUSES))
                .eq("tenant_id", tenant_id)
                .execute()
            )
            if getattr(res, "error", None):
                return set()
            live = {str(r.get("dialer_job_id")) for r in (getattr(res, "data", None) or [])}
            return absent - live
        except Exception as exc:  # noqa: BLE001
            logger.warning("lost-job check failed; not re-dispatching: %s", exc)
            return set()

    async def _reopen_lost_job(self, row: Dict[str, Any]) -> bool:
        """Move one lost row back to the recoverable ``pending`` outbox state."""
        try:
            res = (
                self.db_client.table("dialer_jobs")
                .update({"status": "pending", "updated_at": datetime.utcnow().isoformat()})
                .eq("id", str(row["id"]))
                .eq("tenant_id", str(row["tenant_id"]))
                .eq("campaign_id", str(row["campaign_id"]))
                .eq("lead_id", str(row["lead_id"]))
                .eq("status", str(row["status"]))
                .execute()
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("lost job %s could not be reopened: %s", row.get("id"), exc)
            return False
        if getattr(res, "error", None):
            return False
        logger.warning(
            "re-dispatching dialer job %s (was %s, payload absent from Redis)",
            row.get("id"), row.get("status"),
        )
        return len(getattr(res, "data", None) or []) == 1

    def _restore_pending_job(
        self,
        row: Dict[str, Any],
        *,
        lead: Dict[str, Any],
        first_speaker: Literal["agent", "user"],
        agent_names_pool: Optional[List[str]],
        agent_name_genders: Optional[Dict[str, str]],
        voice_gender: Optional[str],
    ) -> DialerJob:
        """Rehydrate one durable pending row for at-least-once dispatch.

        The database row owns routing and attempt identity. Optional prompt
        metadata is recomputed from the same lead/campaign inputs used for a
        new job (agent-name selection is lead-id seeded and deterministic).
        """
        template, _ = self._create_job_for_lead(
            campaign_id=str(row["campaign_id"]),
            lead=lead,
            tenant_id=str(row["tenant_id"]),
            priority_override=int(row.get("priority") or 5),
            first_speaker=first_speaker,
            agent_names_pool=agent_names_pool,
            agent_name_genders=agent_name_genders,
            voice_gender=voice_gender,
        )
        return template.model_copy(
            update={
                "job_id": str(row["id"]),
                "campaign_id": str(row["campaign_id"]),
                "lead_id": str(row["lead_id"]),
                "tenant_id": str(row["tenant_id"]),
                "phone_number": str(row["phone_number"]),
                "priority": int(row.get("priority") or 5),
                "status": JobStatus.PENDING,
                "attempt_number": int(row.get("attempt_number") or 1),
                "scheduled_at": row.get("scheduled_at") or datetime.utcnow(),
                "created_at": row.get("created_at") or datetime.utcnow(),
            }
        )

    async def _store_jobs_batch(self, jobs_data: List[Dict[str, Any]]) -> List[str]:
        """Persist a complete durable batch and verify every returned ID."""
        if not jobs_data:
            return []

        try:
            response = self.db_client.table("dialer_jobs").insert(jobs_data).execute()
        except Exception as exc:
            raise CampaignDispatchError(
                "Dialer jobs could not be stored",
                jobs_pending=len(jobs_data),
            ) from exc

        if getattr(response, "error", None):
            raise CampaignDispatchError(
                "Dialer jobs could not be stored",
                jobs_pending=len(jobs_data),
            )

        expected_ids = [str(row["id"]) for row in jobs_data]
        returned = getattr(response, "data", None)
        returned_rows = returned if isinstance(returned, list) else []
        returned_ids = [
            str(row.get("id"))
            for row in returned_rows
            if isinstance(row, dict) and row.get("id") is not None
        ]
        if len(returned_ids) != len(expected_ids) or set(returned_ids) != set(expected_ids):
            raise CampaignDispatchError(
                "Dialer job persistence could not be confirmed",
                jobs_pending=len(jobs_data),
            )
        return returned_ids

    async def _withdraw_refused_jobs(
        self, campaign_id: str, tenant_id: Optional[str], jobs_data: List[Dict[str, Any]],
    ) -> None:
        """Cancel the rows a refused start wrote, unless the campaign runs after all.

        When another start won, that campaign is running and these rows are its
        work: a repeat Start queues them. Only rows still ``pending`` change, and a
        failure here never replaces the refusal; the next Start picks them up.
        """
        if not jobs_data:
            return
        try:
            current = await self.get_campaign(campaign_id, tenant_id=tenant_id)
            if current.get("status") == "running" and current.get("direction", "outbound") == "outbound":
                return
            response = (
                self.db_client.table("dialer_jobs")
                .update({"status": "cancelled", "updated_at": datetime.utcnow().isoformat()})
                .eq("tenant_id", str(jobs_data[0]["tenant_id"]))
                .eq("campaign_id", str(campaign_id))
                .in_("id", [str(row["id"]) for row in jobs_data])
                .eq("status", "pending")
                .execute()
            )
            if getattr(response, "error", None):
                raise RuntimeError("refused jobs could not be cancelled")
        except Exception as exc:  # noqa: BLE001 - the refusal itself is what the caller must see
            logger.warning("campaign %s: jobs of a refused start not withdrawn (%s)",
                           campaign_id, type(exc).__name__)

    async def _confirm_job_dispatched(self, job: DialerJob) -> None:
        """Move one durable outbox row from pending to queued exactly once."""
        try:
            response = (
                self.db_client.table("dialer_jobs")
                .update(
                    {
                        "status": "queued",
                        "updated_at": datetime.utcnow().isoformat(),
                    }
                )
                .eq("id", str(job.job_id))
                .eq("tenant_id", str(job.tenant_id))
                .eq("campaign_id", str(job.campaign_id))
                .eq("lead_id", str(job.lead_id))
                .eq("status", "pending")
                .execute()
            )
        except Exception as exc:
            raise RuntimeError("dialer dispatch acknowledgement failed") from exc
        if getattr(response, "error", None):
            raise RuntimeError("dialer dispatch acknowledgement failed")
        rows = getattr(response, "data", None) or []
        if len(rows) == 1 and str(rows[0].get("id")) == str(job.job_id):
            return
        # The dialer can pop the payload before this ack and move the row on
        # (e.g. re-defer to retry_scheduled when its batch is full). A row that
        # has left 'pending' needs no outbox replay, so the dispatch stands.
        try:
            current = (
                self.db_client.table("dialer_jobs")
                .select("id,status")
                .eq("id", str(job.job_id))
                .eq("tenant_id", str(job.tenant_id))
                .eq("campaign_id", str(job.campaign_id))
                .eq("lead_id", str(job.lead_id))
                .execute()
            )
        except Exception as exc:
            raise RuntimeError("dialer dispatch acknowledgement was not exact") from exc
        current_rows = getattr(current, "data", None) or []
        status_now = str(current_rows[0].get("status") or "") if len(current_rows) == 1 else ""
        if status_now and status_now != "pending":
            logger.info(
                "dialer_dispatch_ack_already_owned job=%s status=%s",
                job.job_id, status_now,
            )
            return
        raise RuntimeError("dialer dispatch acknowledgement was not exact")

    async def _dispatch_durable_jobs(
        self,
        queue_service,
        jobs: List[DialerJob],
    ) -> int:
        """Dispatch pending rows at least once and expose partial truth.

        Every ``_DISPATCH_STATUS_CHECK_EVERY`` jobs the campaign is re-read,
        and dispatch stops once it is no longer running (QA F6-04: a 20,000-lead
        start kept pushing cancelled jobs for minutes after Stop). The rest stay
        pending, which Stop cancels. An unreadable status keeps dispatching:
        the dialer re-checks the campaign before every call.
        """
        # Select the protocol before I/O. Never fall back after a possibly
        # successful batch push. Legacy clients without a pool retain their
        # existing per-row acknowledgement contract.
        if getattr(self.db_client, "pool", None) is not None and callable(
            getattr(queue_service, "enqueue_jobs", None)
        ):
            return await self._dispatch_durable_job_batches(queue_service, jobs)
        redis_accepted = 0
        db_acknowledged = 0
        for index, job in enumerate(jobs):
            if index and index % _DISPATCH_STATUS_CHECK_EVERY == 0:
                try:
                    running = await self._campaign_still_running(job.campaign_id, job.tenant_id)
                except Exception as exc:
                    logger.warning(
                        "campaign_dispatch_status_unreadable campaign=%s err=%s — continuing",
                        job.campaign_id, type(exc).__name__,
                    )
                    running = True
                if not running:
                    logger.info(
                        "campaign_dispatch_stopped campaign=%s dispatched=%d left_pending=%d",
                        job.campaign_id, redis_accepted, len(jobs) - index,
                    )
                    break
            try:
                accepted = await queue_service.enqueue_job(job)
            except Exception as exc:
                raise CampaignDispatchError(
                    "Dialer queue dispatch failed",
                    jobs_enqueued=redis_accepted,
                    jobs_pending=len(jobs) - db_acknowledged,
                ) from exc
            if not accepted:
                raise CampaignDispatchError(
                    "Dialer queue dispatch failed",
                    jobs_enqueued=redis_accepted,
                    jobs_pending=len(jobs) - db_acknowledged,
                )
            redis_accepted += 1
            try:
                await self._confirm_job_dispatched(job)
            except Exception as exc:
                # Redis accepted this payload, but without the DB transition a
                # later reconciliation must replay it. The downstream durable
                # (dialer_job_id, attempt_number) fence makes that at-least-once
                # delivery safe.
                raise CampaignDispatchError(
                    "Dialer queue acknowledgement could not be persisted",
                    jobs_enqueued=redis_accepted,
                    jobs_pending=len(jobs) - db_acknowledged,
                ) from exc
            db_acknowledged += 1
        return redis_accepted

    @staticmethod
    def _validate_dispatch_batch(jobs: List[DialerJob]) -> None:
        if not jobs:
            return
        scope = (str(jobs[0].tenant_id), str(jobs[0].campaign_id))
        if len({str(job.job_id) for job in jobs}) != len(jobs) or any(
            (str(job.tenant_id), str(job.campaign_id)) != scope for job in jobs
        ):
            raise ValueError("dialer batch scope is not exact")
        # Invalid IDs must be rejected before Redis receives any payload.
        for value in (*scope, *(str(job.job_id) for job in jobs), *(str(job.lead_id) for job in jobs)):
            if str(uuid.UUID(value)) != value:
                raise ValueError("dialer batch scope requires canonical UUIDs")

    async def _confirm_jobs_dispatched(self, jobs: List[DialerJob]) -> None:
        """ACK exact job/lead pairs together; never overwrite advanced states."""
        if not jobs:
            return
        if len(jobs) > _DISPATCH_STATUS_CHECK_EVERY:
            raise ValueError("dialer acknowledgement batch exceeds 100 jobs")
        self._validate_dispatch_batch(jobs)
        tenant_id, campaign_id = str(jobs[0].tenant_id), str(jobs[0].campaign_id)
        ids = [uuid.UUID(str(job.job_id)) for job in jobs]
        leads = [uuid.UUID(str(job.lead_id)) for job in jobs]
        async with acquire_with_tenant(self.db_client.pool, tenant_id) as conn:
            rows = await conn.fetch(
                """UPDATE dialer_jobs AS j
                   SET status = 'queued', updated_at = NOW()
                   FROM unnest($1::uuid[], $2::uuid[]) AS sent(id, lead_id)
                   WHERE j.id = sent.id AND j.lead_id = sent.lead_id
                     AND j.tenant_id = $3::uuid AND j.campaign_id = $4::uuid
                     AND j.status = 'pending'
                   RETURNING j.id""",
                ids, leads, uuid.UUID(tenant_id), uuid.UUID(campaign_id),
            )
            acknowledged = {str(row["id"]) for row in rows}
            expected = {str(job.job_id): job for job in jobs}
            if not acknowledged <= expected.keys() or len(acknowledged) != len(rows):
                raise RuntimeError("dialer dispatch acknowledgement was not exact")
            missing = [job for job in jobs if str(job.job_id) not in acknowledged]
            if not missing:
                return
            # A worker can consume before the ACK. Read only missing exact
            # pairs; a missing or still-pending row cannot be claimed as ACKed.
            current = await conn.fetch(
                """SELECT j.id, j.status
                   FROM dialer_jobs AS j
                   JOIN unnest($1::uuid[], $2::uuid[]) AS sent(id, lead_id)
                     ON j.id = sent.id AND j.lead_id = sent.lead_id
                   WHERE j.tenant_id = $3::uuid AND j.campaign_id = $4::uuid""",
                [uuid.UUID(str(job.job_id)) for job in missing],
                [uuid.UUID(str(job.lead_id)) for job in missing],
                uuid.UUID(tenant_id), uuid.UUID(campaign_id),
            )
            advanced = {str(row["id"]) for row in current if row["status"] and row["status"] != "pending"}
            if advanced != {str(job.job_id) for job in missing}:
                # Exiting the tenant transaction with an error rolls back the
                # whole ACK, keeping unconfirmed pushes replayable.
                raise RuntimeError("dialer dispatch acknowledgement was not exact")

    async def _dispatch_durable_job_batches(self, queue_service, jobs: List[DialerJob]) -> int:
        try:
            self._validate_dispatch_batch(jobs)
        except (ValueError, TypeError, AttributeError) as exc:
            raise CampaignDispatchError("Dialer batch scope is not exact", jobs_pending=len(jobs)) from exc
        accepted_count = acknowledged_count = 0
        for offset in range(0, len(jobs), _DISPATCH_STATUS_CHECK_EVERY):
            batch = jobs[offset:offset + _DISPATCH_STATUS_CHECK_EVERY]
            if offset:
                try:
                    running = await self._campaign_still_running(batch[0].campaign_id, batch[0].tenant_id)
                except Exception as exc:
                    logger.warning(
                        "campaign_dispatch_status_unreadable campaign=%s err=%s — continuing",
                        batch[0].campaign_id, type(exc).__name__,
                    )
                    running = True
                if not running:
                    break
            try:
                accepted = await queue_service.enqueue_jobs(batch)
            except Exception as exc:
                # Transport ambiguity: only earlier confirmed replies count.
                # This batch may have reached Redis and stays replayable.
                raise CampaignDispatchError(
                    "Dialer queue batch dispatch could not be confirmed",
                    jobs_enqueued=accepted_count, jobs_pending=len(jobs) - acknowledged_count,
                ) from exc
            if not isinstance(accepted, list) or len(accepted) != len(batch) or any(
                type(value) is not bool for value in accepted
            ):
                raise CampaignDispatchError(
                    "Dialer queue batch acceptance was not exact",
                    jobs_enqueued=accepted_count, jobs_pending=len(jobs) - acknowledged_count,
                )
            accepted_count += sum(accepted)
            if not all(accepted):
                raise CampaignDispatchError(
                    "Dialer queue batch dispatch failed",
                    jobs_enqueued=accepted_count, jobs_pending=len(jobs) - acknowledged_count,
                )
            try:
                await self._confirm_jobs_dispatched(batch)
            except Exception as exc:
                raise CampaignDispatchError(
                    "Dialer queue acknowledgement could not be persisted",
                    jobs_enqueued=accepted_count, jobs_pending=len(jobs) - acknowledged_count,
                ) from exc
            acknowledged_count += len(batch)
        return accepted_count

    async def _campaign_still_running(self, campaign_id: str, tenant_id: str) -> bool:
        """Whether a campaign being dispatched is still running (QA F6-04)."""
        response = (
            self.db_client.table("campaigns")
            .select("status")
            .eq("id", str(campaign_id))
            .eq("tenant_id", str(tenant_id))
            .execute()
        )
        if getattr(response, "error", None):
            raise RuntimeError("campaign status unavailable")
        rows = getattr(response, "data", None) or []
        return bool(rows) and rows[0].get("status") == "running"

    async def _refuse_lost_start(self, campaign_id, tenant_id, observed_statuses) -> None:
        """The guarded start UPDATE matched no row: another start won it, or the
        campaign changed since this start read it. Say which (QA F2-09)."""
        current = await self.get_campaign(campaign_id, tenant_id=tenant_id)
        if current.get("direction", "outbound") == "outbound":
            if current.get("status") == "running":
                raise CampaignStateError("Campaign is already running")
            if current.get("status") not in observed_statuses:
                raise CampaignStateError(
                    "Campaign changed while it was starting. Check its status and start it again."
                )
        raise CampaignDirectionError(
            "Campaign direction changed; outbound start was refused"
        )

    async def _update_campaign_status(
        self,
        campaign_id: str,
        status: str,
        total_leads: Optional[int] = None,
        tenant_id: Optional[str] = None,
        stamp_started_at: bool = True,
        from_statuses: Optional[Sequence[str]] = None,
    ) -> None:
        """Update campaign status and metadata.

        ``tenant_id`` is applied to the UPDATE as defense-in-depth alongside
        RLS (see ``_resolve_tenant_id``). Callers within start_campaign pass
        the ORIGINAL entry-point tenant scope (``scoping_tenant_id``), never
        the "default-tenant" literal fallback used for job creation — that
        fallback string would not match a real row's tenant_id and would
        silently zero out this update.

        ``from_statuses`` makes the write a compare-and-set: the row changes
        only while its status is still one of them (start passes the status it
        read). A miss is refused by ``_refuse_lost_start``; None keeps the
        plain write.
        """
        update_data = {"status": status}
        if stamp_started_at:
            update_data["started_at"] = datetime.utcnow().isoformat()
        if total_leads is not None:
            update_data["total_leads"] = total_leads

        scoped_tenant = self._resolve_tenant_id(tenant_id)
        query = (
            self.db_client.table("campaigns")
            .update(update_data)
            .eq("id", campaign_id)
        )
        if scoped_tenant:
            query = query.eq("tenant_id", scoped_tenant)
        if from_statuses is not None:
            query = query.in_("status", list(from_statuses))
        response = query.eq("direction", "outbound").execute()
        if getattr(response, "error", None):
            raise CampaignError("Failed to update campaign status")
        if not getattr(response, "data", None):
            if from_statuses is not None:
                await self._refuse_lost_start(campaign_id, tenant_id, from_statuses)
            raise CampaignDirectionError(
                "Campaign direction changed; outbound start was refused"
            )


# =========================================================================
# Factory function for dependency injection
# =========================================================================

def get_campaign_service(db_client: Client) -> CampaignService:
    """
    Factory function for FastAPI dependency injection.

    Usage:
        @router.post("/campaigns/{id}/start")
        async def start(
            id: str,
            service: CampaignService = Depends(get_campaign_service)
        ):
            return await service.start_campaign(id)
    """
    return CampaignService(db_client)
