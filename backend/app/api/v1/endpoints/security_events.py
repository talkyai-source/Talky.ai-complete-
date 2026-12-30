"""
Security Events API Endpoints

Management of high-priority security alerts requiring action.
"""
import asyncio
from datetime import datetime, timedelta, timezone
from typing import Annotated, Literal, Optional
from uuid import UUID

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.v1.dependencies import get_audit_logger, get_db_pool, require_permissions
from app.api.v1.endpoints.audit_logs import (
    require_platform_partner_filter,
    resolve_tenant_scope,
    validate_read_bounds,
)
from app.core.db_utils import acquire_with_tenant
from app.core.security.rbac import UserRole, normalize_role
from app.domain.services.audit_logger import AuditEvent, AuditLogger

router = APIRouter(prefix="/admin/security-events", tags=["Security Events"])


def _sla_deadline_for(severity: str) -> datetime:
    hours = {
        "CRITICAL": 4,
        "HIGH": 12,
        "MEDIUM": 24,
        "LOW": 72,
        "INFO": 168,
    }
    return datetime.utcnow() + timedelta(hours=hours.get(severity.upper(), 24))


def _row_to_response(row) -> "SecurityEventResponse":
    return SecurityEventResponse(
        event_id=row["event_id"],
        created_at=row["created_at"],
        event_type=row["event_type"],
        severity=row["severity"],
        status=row["status"],
        tenant_id=row["tenant_id"],
        user_id=row["user_id"],
        title=row["title"],
        description=row["description"],
        detection_source=row["detection_source"],
        evidence=row["evidence"],
        assigned_to=row["assigned_to"],
        resolved_at=row["resolved_at"],
        resolved_by=row["resolved_by"],
        resolution_notes=row["resolution_notes"],
        auto_action_taken=row["auto_action_taken"],
        sla_deadline=row["sla_deadline"],
    )


class SecurityEventCreate(BaseModel):
    """Create security event request"""
    event_type: str
    severity: str = Field(..., enum=["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"])
    title: str
    description: str
    tenant_id: Optional[UUID] = None
    user_id: Optional[UUID] = None
    evidence: Optional[dict] = None


class SecurityEventUpdate(BaseModel):
    """Update security event request"""
    status: Optional[Literal["open", "investigating", "resolved", "false_positive", "escalated"]] = None
    assigned_to: Optional[UUID] = None
    resolution_notes: Optional[str] = None


class SecurityEventResponse(BaseModel):
    """Security event response"""
    event_id: UUID
    created_at: datetime
    event_type: str
    severity: str
    status: str
    tenant_id: Optional[UUID]
    user_id: Optional[UUID]
    title: str
    description: Optional[str]
    detection_source: str
    evidence: Optional[dict]
    assigned_to: Optional[UUID]
    resolved_at: Optional[datetime]
    resolved_by: Optional[UUID]
    resolution_notes: Optional[str]
    auto_action_taken: Optional[str]
    sla_deadline: Optional[datetime]


@router.get("/events", response_model=list[SecurityEventResponse])
async def list_security_events(
    status: Optional[Literal["open", "investigating", "resolved", "false_positive", "escalated"]] = None,
    severity: Optional[Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]] = None,
    tenant_id: Optional[UUID] = None,
    assigned_to: Optional[UUID] = None,
    detection_source: Optional[str] = None,
    limit: int = Query(100, ge=1, le=200),
    offset: int = Query(0, ge=0, le=10000),
    event_type: Annotated[Optional[str], Query(max_length=50, description="Exact event type")] = None,
    event_group: Optional[Literal["failed_login", "rate_limit_violation", "suspicious_activity"]] = None,
    user_query: Annotated[Optional[str], Query(max_length=255, description="Literal current subject name/email or saved subject UUID")] = None,
    partner_id: Annotated[Optional[UUID], Query(description="Platform only: current child tenant assignment")] = None,
    start_date: Annotated[Optional[datetime], Query(description="Inclusive start, with timezone")] = None,
    end_date: Annotated[Optional[datetime], Query(description="Inclusive end, with timezone")] = None,
    before_time: Optional[datetime] = None,
    before_id: Optional[UUID] = None,
    current_user: dict = Depends(require_permissions(["security:read"])),
    db_pool=Depends(get_db_pool),
):
    """Read canonical raw rows; optional seek preserves live descending order."""
    validate_read_bounds(start_date, end_date, before_time, before_id, offset)
    require_platform_partner_filter(current_user, partner_id)
    conditions = []
    params = []
    param_idx = 1

    if status:
        conditions.append(f"status = ${param_idx}")
        params.append(status)
        param_idx += 1
    if severity:
        conditions.append(f"severity = ${param_idx}")
        params.append(severity)
        param_idx += 1
    # CROSS-TENANT FIX (2026-07-31). This was:
    #     scoped_tenant_id = tenant_id or current_user.get("tenant_id")
    # — the CLIENT-SUPPLIED `tenant_id` query param won over the caller's own
    # tenant, so any authenticated holder of `security:read` could read another
    # tenant's security events (evidence blobs, IPs, investigation notes) just
    # by passing ?tenant_id=<victim>. RLS runs BYPASSRLS in production, so this
    # predicate is the only isolation there is.
    #
    # The param is kept as an operator convenience but is now VALIDATED, never
    # trusted: for a tenant caller it may only ever narrow to their own tenant.
    # A platform_admin is the cross-tenant role and may name any tenant (or
    # none); a home tenant on their profile does not pin them.
    scoped_tenant_id = resolve_tenant_scope(
        current_user, tenant_id, denied_detail="Cannot access other tenant events"
    )
    if scoped_tenant_id:
        conditions.append(f"tenant_id = ${param_idx}")
        params.append(scoped_tenant_id)
        param_idx += 1
    if assigned_to:
        conditions.append(f"assigned_to = ${param_idx}")
        params.append(assigned_to)
        param_idx += 1
    if detection_source:
        conditions.append(f"detection_source = ${param_idx}")
        params.append(detection_source)
        param_idx += 1
    if event_type:
        conditions.append(f"event_type = ${param_idx}")
        params.append(event_type)
        param_idx += 1
    if event_group:
        groups = {
            "failed_login": ("failed_login", "failed_login_user_not_found", "failed_login_wrong_password", "account_lockout"),
            "rate_limit_violation": ("rate_limit_violation", "rate_limit_exceeded"),
            "suspicious_activity": ("suspicious_activity", "session_hijacking_detected"),
        }
        conditions.append(f"event_type = ANY(${param_idx}::text[])")
        params.append(list(groups[event_group]))
        param_idx += 1
    if user_query and user_query.strip():
        literal = user_query.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        conditions.append(f"""(s.user_id::text ILIKE ${param_idx} OR EXISTS (
            SELECT 1 FROM user_profiles p WHERE p.id=s.user_id
            AND (p.name ILIKE ${param_idx} OR p.email ILIKE ${param_idx})))""")
        params.append("%" + literal + "%")
        param_idx += 1
    if partner_id:
        conditions.append(f"""EXISTS (SELECT 1 FROM tenants t WHERE t.id=s.tenant_id
            AND t.white_label_partner_id=${param_idx})""")
        params.append(partner_id)
        param_idx += 1
    if start_date is not None:
        conditions.append(f"created_at >= ${param_idx}")
        params.append(start_date)
        param_idx += 1
    if end_date is not None:
        conditions.append(f"created_at <= ${param_idx}")
        params.append(end_date)
        param_idx += 1
    if before_time is not None:
        conditions.append(f"(created_at,event_id) < (${param_idx},${param_idx + 1})")
        params.extend([before_time, before_id])
        param_idx += 2

    where_clause = f"WHERE {' AND '.join(conditions)}" if conditions else ""
    query = f"""
        SELECT s.*
        FROM security_events s
        {where_clause}
        ORDER BY created_at DESC,event_id DESC
        LIMIT ${param_idx} OFFSET ${param_idx + 1}
    """
    params.extend([limit, offset])

    # A verified platform list can search current subjects in another tenant;
    # the requested event tenant/partner remain explicit SQL predicates.
    platform_read = normalize_role(current_user.get("role")) == UserRole.PLATFORM_ADMIN
    try:
        async with asyncio.timeout(5):
            async with acquire_with_tenant(db_pool, None if platform_read else scoped_tenant_id) as conn:
                rows = await conn.fetch(query, *params)
            return [_row_to_response(row) for row in rows]
    except asyncio.CancelledError:
        raise
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=503, detail={
            "code": "security_events_unavailable", "message": "Security events are temporarily unavailable",
        }) from exc


@router.get("/events/{event_id}", response_model=SecurityEventResponse)
async def get_security_event(
    event_id: UUID,
    current_user: dict = Depends(require_permissions(["security:read"])),
    db_pool=Depends(get_db_pool),
):
    """Get a specific security event"""
    user_tenant_id = resolve_tenant_scope(
        current_user, None, denied_detail="Cannot access other tenant events"
    )
    async with acquire_with_tenant(db_pool, user_tenant_id) as conn:
        if user_tenant_id:
            # A tenant caller's statement can only ever match its own tenant's row.
            row = await conn.fetchrow(
                "SELECT * FROM security_events WHERE event_id = $1 AND tenant_id = $2",
                event_id,
                user_tenant_id,
            )
        else:
            # A platform operator may resolve an event before its tenant is known.
            row = await conn.fetchrow(
                "SELECT * FROM security_events WHERE event_id = $1",
                event_id,
            )
    if not row:
        raise HTTPException(status_code=404, detail="Event not found")
    # Compare as strings — asyncpg returns uuid columns as `uuid.UUID` while
    # current_user.tenant_id is a string from the JWT, so a direct `!=` would
    # always trip and 403 the legitimate owner.
    if user_tenant_id and str(row["tenant_id"]) != str(user_tenant_id):
        raise HTTPException(status_code=403, detail="Cannot access other tenant events")
    return _row_to_response(row)


@router.post("/events")
async def create_security_event(
    data: SecurityEventCreate,
    current_user: dict = Depends(require_permissions(["security:write"])),
    audit_logger: AuditLogger = Depends(get_audit_logger),
    db_pool=Depends(get_db_pool),
):
    """Create a new security event (typically called by automated systems)"""
    # Same cross-tenant defect as the list route, on the WRITE side: the
    # body-supplied tenant_id used to win, so a caller with `security:write`
    # could insert events attributed to ANY tenant — poisoning another
    # customer's security console, or burying a real event under noise.
    # The field may only narrow to the caller's own tenant.
    scoped_tenant_id = resolve_tenant_scope(
        current_user, data.tenant_id, denied_detail="Cannot access other tenant events"
    )
    # A tenant-less platform operator may create a platform-level event.
    async with acquire_with_tenant(db_pool, scoped_tenant_id) as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO security_events (
                event_type, severity, status, tenant_id, user_id,
                detection_source, title, description, evidence, sla_deadline
            ) VALUES ($1, $2, 'open', $3, $4, 'manual', $5, $6, $7, $8)
            RETURNING *
            """,
            data.event_type,
            data.severity,
            scoped_tenant_id,
            data.user_id,
            data.title,
            data.description,
            data.evidence,
            _sla_deadline_for(data.severity),
        )

    # Log creation
    await audit_logger.log(
        event_type=AuditEvent.SUSPICIOUS_ACTIVITY,
        action="security_event_created",
        actor_id=current_user["id"],
        tenant_id=scoped_tenant_id,
        resource_type="security_event",
        resource_id=row["event_id"],
        metadata={
            "event_type": data.event_type,
            "severity": data.severity,
            "title": data.title,
        },
    )

    return _row_to_response(row)


@router.patch("/events/{event_id}")
async def update_security_event(
    event_id: UUID,
    data: SecurityEventUpdate,
    current_user: dict = Depends(require_permissions(["security:write"])),
    audit_logger: AuditLogger = Depends(get_audit_logger),
    db_pool=Depends(get_db_pool),
):
    """Update security event status or assignment"""
    assignments = []
    params = []
    idx = 1
    if data.status is not None:
        assignments.append(f"status = ${idx}")
        params.append(data.status)
        idx += 1
    if data.assigned_to is not None:
        assignments.append(f"assigned_to = ${idx}")
        params.append(data.assigned_to)
        idx += 1
        assignments.append(f"first_response_at = COALESCE(first_response_at, ${idx})")
        params.append(datetime.utcnow())
        idx += 1
    if data.resolution_notes is not None:
        assignments.append(f"resolution_notes = ${idx}")
        params.append(data.resolution_notes)
        idx += 1
    if not assignments:
        raise HTTPException(status_code=400, detail="No updates provided")

    # Keep the explicit tenant predicate as defence in depth alongside RLS. A
    # cross-tenant event_id updates zero rows; a tenant-less platform admin is
    # intentionally unscoped.
    params.append(event_id)
    tenant_clause = f"WHERE event_id = ${idx}"
    scoped_tenant_id = resolve_tenant_scope(
        current_user, None, denied_detail="Cannot access other tenant events"
    )
    if scoped_tenant_id:
        params.append(scoped_tenant_id)
        tenant_clause += f" AND tenant_id = ${idx + 1}"
    try:
        async with acquire_with_tenant(db_pool, scoped_tenant_id) as conn:
            row = await conn.fetchrow(
                f"""
            UPDATE security_events
               SET {', '.join(assignments)}
             {tenant_clause}
             RETURNING *
            """,
                *params,
            )
    except asyncpg.ForeignKeyViolationError as exc:
        raise HTTPException(status_code=400, detail="The person to assign does not exist.") from exc
    if not row:
        raise HTTPException(status_code=404, detail="Event not found")

    # Log update
    await audit_logger.log(
        event_type=AuditEvent.SUSPICIOUS_ACTIVITY,
        action="security_event_updated",
        actor_id=current_user["id"],
        resource_type="security_event",
        resource_id=event_id,
        metadata={
            "status": data.status,
            "assigned_to": str(data.assigned_to) if data.assigned_to else None,
        },
    )

    return _row_to_response(row)


@router.post("/events/{event_id}/resolve")
async def resolve_security_event(
    event_id: UUID,
    resolution_notes: str,
    current_user: dict = Depends(require_permissions(["security:write"])),
    audit_logger: AuditLogger = Depends(get_audit_logger),
    db_pool=Depends(get_db_pool),
):
    """Mark a security event as resolved"""
    # Keep the explicit tenant predicate as defence in depth alongside RLS.
    params = [datetime.utcnow(), current_user["id"], resolution_notes, event_id]
    tenant_clause = "WHERE event_id = $4"
    scoped_tenant_id = resolve_tenant_scope(
        current_user, None, denied_detail="Cannot access other tenant events"
    )
    if scoped_tenant_id:
        params.append(scoped_tenant_id)
        tenant_clause += " AND tenant_id = $5"
    async with acquire_with_tenant(db_pool, scoped_tenant_id) as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE security_events
               SET status = 'resolved',
                   resolved_at = $1,
                   resolved_by = $2,
                   resolution_notes = $3
             {tenant_clause}
             RETURNING *
            """,
            *params,
        )
    if not row:
        raise HTTPException(status_code=404, detail="Event not found")

    await audit_logger.log(
        event_type=AuditEvent.SUSPICIOUS_ACTIVITY,
        action="security_event_resolved",
        actor_id=current_user["id"],
        resource_type="security_event",
        resource_id=event_id,
        metadata={"resolution_notes": resolution_notes},
    )

    return _row_to_response(row)


@router.get("/alerts/open")
async def get_open_alerts(
    current_user: dict = Depends(require_permissions(["security:read"])),
    db_pool=Depends(get_db_pool),
):
    """Get open high-priority security alerts"""
    scoped_tenant_id = resolve_tenant_scope(
        current_user, None, denied_detail="Cannot access other tenant events"
    )
    params = []
    tenant_clause = ""
    if scoped_tenant_id:
        tenant_clause = "AND tenant_id = $1"
        params.append(scoped_tenant_id)
    async with acquire_with_tenant(db_pool, scoped_tenant_id) as conn:
        rows = await conn.fetch(
            f"""
            SELECT *,
                   COUNT(*) FILTER (WHERE severity = 'CRITICAL') OVER () AS all_critical,
                   COUNT(*) FILTER (WHERE severity = 'HIGH') OVER () AS all_high,
                   COUNT(*) FILTER (WHERE sla_deadline < NOW()) OVER () AS all_overdue
            FROM security_events
            WHERE status IN ('open', 'investigating', 'escalated')
              AND severity IN ('CRITICAL', 'HIGH')
              {tenant_clause}
            ORDER BY severity = 'CRITICAL' DESC, created_at DESC
            LIMIT 50
            """,
            *params,
        )
    # Every row carries the totals, which also count the alerts beyond the 50 listed.
    return {
        "critical_count": rows[0]["all_critical"] if rows else 0,
        "high_count": rows[0]["all_high"] if rows else 0,
        "overdue_count": rows[0]["all_overdue"] if rows else 0,
        "alerts": [_row_to_response(row).model_dump(mode="json") for row in rows],
    }


@router.get("/alerts/overdue")
async def get_overdue_alerts(
    current_user: dict = Depends(require_permissions(["security:read"])),
    db_pool=Depends(get_db_pool),
):
    """Get alerts past their SLA deadline"""
    scoped_tenant_id = resolve_tenant_scope(
        current_user, None, denied_detail="Cannot access other tenant events"
    )
    params = [datetime.utcnow()]
    tenant_clause = ""
    if scoped_tenant_id:
        tenant_clause = "AND tenant_id = $2"
        params.append(scoped_tenant_id)
    async with acquire_with_tenant(db_pool, scoped_tenant_id) as conn:
        rows = await conn.fetch(
            f"""
            SELECT *
            FROM security_events
            WHERE status IN ('open', 'investigating', 'escalated')
              AND sla_deadline IS NOT NULL
              AND sla_deadline < $1
              {tenant_clause}
            ORDER BY sla_deadline ASC
            """,
            *params,
        )
    return {
        "overdue_count": len(rows),
        "alerts": [_row_to_response(row).model_dump(mode="json") for row in rows],
    }


@router.post("/events/{event_id}/escalate")
async def escalate_event(
    event_id: UUID,
    reason: str,
    current_user: dict = Depends(require_permissions(["security:escalate"])),
    audit_logger: AuditLogger = Depends(get_audit_logger),
    db_pool=Depends(get_db_pool),
):
    """Escalate a security event to senior team"""
    # Keep the explicit tenant predicate as defence in depth alongside RLS.
    params = [reason, event_id]
    tenant_clause = "WHERE event_id = $2"
    scoped_tenant_id = resolve_tenant_scope(
        current_user, None, denied_detail="Cannot access other tenant events"
    )
    if scoped_tenant_id:
        params.append(scoped_tenant_id)
        tenant_clause += " AND tenant_id = $3"
    async with acquire_with_tenant(db_pool, scoped_tenant_id) as conn:
        row = await conn.fetchrow(
            f"""
            UPDATE security_events
               SET status = 'escalated',
                   resolution_notes = CASE
                       WHEN resolution_notes IS NULL OR resolution_notes = '' THEN $1
                       ELSE resolution_notes || E'\n\nEscalation: ' || $1
                   END
             {tenant_clause}
             RETURNING *
            """,
            *params,
        )
    if not row:
        raise HTTPException(status_code=404, detail="Event not found")

    await audit_logger.log(
        event_type=AuditEvent.SUSPICIOUS_ACTIVITY,
        action="security_event_escalated",
        actor_id=current_user["id"],
        resource_type="security_event",
        resource_id=event_id,
        metadata={"escalation_reason": reason},
    )

    return _row_to_response(row)
