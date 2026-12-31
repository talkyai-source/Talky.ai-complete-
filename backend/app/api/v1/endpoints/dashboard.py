"""
Dashboard Endpoints
Provides aggregated metrics for the dashboard overview
"""
import logging
from datetime import datetime, timezone
from typing import Annotated, Literal, Optional, Dict
from fastapi import APIRouter, HTTPException, Depends, Query
from pydantic import BaseModel, Field
from app.core.postgres_adapter import Client

from app.api.v1.dependencies import get_db_client, get_current_user, CurrentUser
from app.core.security.rbac import Permission, require_permission
from app.utils.tenant_filter import apply_tenant_filter
from app.domain.services.reporting_time import (
    ReportingTimeUnavailable, local_month_range, resolve_reporting_zone,
)
from app.api.v1.workspace_required import require_workspace


def _start_of_current_month_utc() -> str:
    """First instant of the current calendar month in UTC, ISO-8601.

    Existing calendar-month dashboard window. This does not establish a
    paid subscription anniversary/reset policy; OP01 leaves that decision open.
    """
    now = datetime.now(timezone.utc)
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/dashboard", tags=["dashboard"])
_require_analytics_read = require_permission(Permission.ANALYTICS_READ)


class DashboardSummary(BaseModel):
    """Dashboard summary response.

    Fields are filled in two passes:
      1. Lifetime / current-month aggregates from the `calls` table.
      2. Live state — active_calls and queued_jobs — read from the rows
         the dialer / telephony layer is actively working on right now.

    Frontend KPIs read these directly. The previous dashboard page derived
    `active_calls` and `avg_call_duration_seconds` client-side from
    synthetic per-bucket values (formulas like `total * 0.18 + 6`). Those
    are gone; this response is the authoritative source.
    """
    total_calls: int
    timezone: str = "UTC"
    answered_calls: int
    failed_calls: int
    # Calls this month in neither list (no outcome yet, or an unlisted outcome).
    other_calls: int = 0
    minutes_used: Optional[int] = None
    minutes_remaining: Optional[int] = None
    minutes_state: Literal["known", "unlimited", "unavailable"] = "unavailable"
    minutes_included: Optional[int] = Field(
        default=None,
        description=(
            "Current recorded allocation; null when unavailable. Zero is unlimited "
            "only when minutes_state explicitly says unlimited."
        ),
    )
    active_campaigns: int

    # New live + aggregate fields
    active_calls: int = Field(
        default=0,
        description=(
            "Outbound, non-test calls being placed or on the line for this tenant "
            "— status IN ('queued','initiated','dialing','ringing','answered',"
            "'in_call','in_progress'). Source of the Dashboard's 'Active Calls' KPI."
        ),
    )
    avg_call_duration_seconds: int = Field(
        default=0,
        description=(
            "Mean duration_seconds across this tenant's terminal calls "
            "in the current reporting calendar month. Source of the Dashboard's "
            "'Avg Duration' KPI."
        ),
    )
    queued_jobs: int = Field(
        default=0,
        description=(
            "Pending dialer_jobs for this tenant — status IN "
            "('pending','retry_scheduled'). Drives the call-stats hover "
            "card on the dashboard."
        ),
    )
    outcome_breakdown: Dict[str, int] = Field(
        default_factory=dict,
        description=(
            "Counts of `calls.outcome` values for the current reporting calendar "
            "month. Source of the Dashboard's outcomes pie chart "
            "(replaces synthesised completed/voicemail/callback splits)."
        ),
    )


@router.get(
    "/summary",
    response_model=DashboardSummary,
    dependencies=[Depends(_require_analytics_read)],
)
async def get_dashboard_summary(
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
    tz: Annotated[Optional[str], Query(description="IANA reporting timezone; defaults to the account setting, then UTC")] = None,
):
    """
    Get aggregated dashboard metrics.
    
    Used by: /dashboard main page overview widgets.
    
    Returns:
        - Total calls count
        - Answered/failed call breakdown
        - Minutes usage
        - Active campaigns count
    """
    require_workspace(current_user)
    try:
        # 1. Total calls count (uses PostgreSQL count, no rows transferred)
        try:
            zone = resolve_reporting_zone(db_client, current_user.tenant_id, requested=tz)
            month_start_iso, month_end_iso = local_month_range(zone=zone)
        except ValueError:
            raise HTTPException(status_code=400, detail="Invalid reporting timezone or calendar range.")
        total_q = (
            db_client.table("calls")
            .select("id", count="exact")
            .gte("created_at", month_start_iso)
            .lt("created_at", month_end_iso)
            .eq("direction", "outbound")
            .eq("is_test", False)
        )
        total_q = apply_tenant_filter(total_q, current_user.tenant_id)
        total_resp = total_q.execute()
        total_calls = total_resp.count or 0

        # 2-3. Month's calls — load (outcome, duration) ONCE and key on
        #    `outcome`, NOT `status`. Calls finish as status='ended'/'completed'
        #    with the real result in `outcome`; the old status filters
        #    (answered/completed/in_progress, failed/no_answer/busy) missed every
        #    'ended' call, so minutes + answered were a small fraction of reality
        #    and failed was always 0. Billing below uses its own canonical meter.
        from app.domain.services.call_outcomes import (
            ANSWERED_OUTCOMES as _ANSWERED_OUTCOMES,
            FAILED_OUTCOMES as _FAILED_OUTCOMES,
        )
        month_q = db_client.table("calls").select(
            "id,outcome,duration_seconds,is_test,direction,billing_status"
        )
        month_q = apply_tenant_filter(month_q, current_user.tenant_id)
        month_q = month_q.gte("created_at", month_start_iso).lt("created_at", month_end_iso)
        month_rows = month_q.execute().data or []

        customer_month_rows = [
            row for row in month_rows if not bool(row.get("is_test"))
        ]
        # The dashboard is an outbound-performance surface. Billing minutes
        # below remain shared across both directions, but performance cards,
        # active calls and outcome charts must use one consistent population:
        # real outbound calls in the current reporting month. Missing direction is
        # treated as outbound for legacy fixtures/rows, matching the DB default.
        performance_month_rows = [
            row
            for row in customer_month_rows
            if row.get("direction", "outbound") != "inbound"
        ]
        answered_calls = sum(
            1
            for row in performance_month_rows
            if (row.get("outcome") or "") in _ANSWERED_OUTCOMES
        )
        failed_calls = sum(
            1
            for row in performance_month_rows
            if (row.get("outcome") or "") in _FAILED_OUTCOMES
        )
        other_calls = len(performance_month_rows) - answered_calls - failed_calls
        from app.services.scripts.tenant_minutes import compute_tenant_minutes_status
        meter = await compute_tenant_minutes_status(getattr(db_client, "pool", None), current_user.tenant_id)
        minutes_used = meter.used_minutes

        # Get active campaigns count with tenant filtering
        campaigns_query = (
            db_client.table("campaigns")
            .select("id", count="exact")
            .eq("status", "running")
            .eq("direction", "outbound")
        )
        campaigns_query = apply_tenant_filter(campaigns_query, current_user.tenant_id)
        campaigns_response = campaigns_query.execute()
        active_campaigns = campaigns_response.count or 0

        minutes_allocated = meter.allocated
        minutes_remaining = meter.allowance()["minutes_remaining"]

        # 4. Active calls — anything currently being placed / on the line
        # for this tenant. Used as the Dashboard's "Active Calls" KPI.
        active_q = db_client.table("calls").select("id", count="exact")
        active_q = apply_tenant_filter(active_q, current_user.tenant_id)
        active_q = active_q.eq("direction", "outbound").eq("is_test", False)
        # Live, pre-terminal states (calls terminate as 'ended'/'completed').
        active_q = active_q.in_("status", [
            "queued", "initiated", "dialing", "ringing", "answered",
            "in_call", "in_progress",
        ])
        active_resp = active_q.execute()
        active_calls = active_resp.count or 0

        # 5. Average call duration in the current reporting month.
        # Reuses the same answered_resp.data we already loaded above so we
        # don't pay for a second SELECT. We compute the mean only over rows
        # that have a non-null duration_seconds — the row exists at
        # status='in_progress' before duration is written, and counting
        # those as 0 would drag the mean down for tenants with active calls.
        durations: list[int] = [
            int(r.get("duration_seconds") or 0)
            for r in performance_month_rows
            if (r.get("duration_seconds") or 0) > 0
        ]
        avg_call_duration_seconds = (
            int(round(sum(durations) / len(durations))) if durations else 0
        )

        # 6. Queued dialer_jobs — pending work the dialer worker hasn't
        # started yet. Drives the dashboard's hover-card "Queue size".
        try:
            queue_q = db_client.table("dialer_jobs").select("id", count="exact")
            queue_q = apply_tenant_filter(queue_q, current_user.tenant_id)
            queue_q = queue_q.in_("status", ["pending", "retry_scheduled"])
            queued_jobs = queue_q.execute().count or 0
        except Exception:
            # dialer_jobs may be empty / not yet provisioned for new
            # tenants; treat as zero rather than 500.
            queued_jobs = 0

        # 7. Outcome breakdown for the current reporting month.
        # Used by the dashboard's outcomes pie chart (which previously
        # invented completed/voicemail/callback ratios).
        outcome_breakdown: Dict[str, int] = {}
        for row in performance_month_rows:
            key = (row.get("outcome") or "unknown") or "unknown"
            outcome_breakdown[key] = outcome_breakdown.get(key, 0) + 1

        return DashboardSummary(
            total_calls=total_calls,
            timezone=str(zone),
            answered_calls=answered_calls,
            failed_calls=failed_calls,
            other_calls=other_calls,
            minutes_used=minutes_used,
            minutes_remaining=minutes_remaining,
            minutes_state=meter.state,
            minutes_included=minutes_allocated,
            active_campaigns=active_campaigns,
            active_calls=active_calls,
            avg_call_duration_seconds=avg_call_duration_seconds,
            queued_jobs=queued_jobs,
            outcome_breakdown=outcome_breakdown,
        )
    
    except HTTPException:
        raise
    except ReportingTimeUnavailable:
        raise HTTPException(status_code=503, detail="Reporting timezone unavailable.", headers={"Retry-After": "10"})
    except Exception as e:
        logger.error(f"Failed to fetch dashboard summary: {e}", exc_info=True)
        raise HTTPException(
            status_code=500,
            detail="Failed to fetch dashboard summary"
        )
