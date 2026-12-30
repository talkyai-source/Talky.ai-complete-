"""Staff upkeep: put a customer back on standard call limits, close many old security events, list held minutes."""
from datetime import datetime
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import AwareDatetime, BaseModel

from app.api.v1.dependencies import (
    CurrentUser,
    get_audit_logger,
    get_db_client,
    require_platform_admin,
)
from app.core.db_utils import acquire_with_tenant
from app.core.postgres_adapter import Client
from app.core.security.platform_admin_guard import require_platform_admin_mutation
from app.domain.services.audit_logger import AuditEvent, AuditLogger

from .staff_controls import StaffReason

router = APIRouter()
CLOSE_AT_ONCE = 5_000  # other audited actions wait while this runs; the page asks again while some remain


class StandardLimits(BaseModel):
    changed: bool


class CloseEvents(StaffReason):
    before: AwareDatetime
    event_type: Optional[str] = None
    severity: Optional[Literal["CRITICAL", "HIGH", "MEDIUM", "LOW", "INFO"]] = None


class ClosedEvents(BaseModel):
    closed: int
    remaining: int


class HeldCall(BaseModel):
    call_id: UUID
    tenant_id: UUID
    tenant_name: Optional[str]
    created_at: datetime
    duration_seconds: Optional[int]
    hold_reason: Optional[str]


class HeldCalls(BaseModel):
    items: list[HeldCall]


@router.post("/tenants/{tenant_id}/call-limits/standard", response_model=StandardLimits)
async def use_standard_call_limits(
    tenant_id: UUID, body: StaffReason,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Drop the customer's own limits: the plan and the standard values decide again."""
    async with acquire_with_tenant(db_client.pool, None, user_id=admin_user.id) as conn:
        await audit_logger.lock_transaction(conn)
        await require_platform_admin_mutation(conn, admin_user.id)
        # The same lock as the save, so a save and this cannot both win.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('tenant_call_limits:' || $1::text))", str(tenant_id))
        ended = await conn.fetch(
            "UPDATE tenant_call_limits SET is_active = FALSE, effective_until = NOW() "
            "WHERE tenant_id = $1 AND is_active RETURNING id", tenant_id)
        if not ended and not await conn.fetchval("SELECT EXISTS (SELECT 1 FROM tenants WHERE id = $1)", tenant_id):
            raise HTTPException(status_code=404, detail="Tenant not found")
        if ended:
            await audit_logger.log_in_transaction(
                conn, event_type=AuditEvent.LIMITS_CHANGED, action="call_limits_set_to_standard",
                actor_id=admin_user.id, actor_role="platform_admin", tenant_id=tenant_id,
                resource_type="tenant", resource_id=tenant_id, metadata={"reason": body.reason})
    return {"changed": bool(ended)}


@router.post("/security-events/events/close-many", response_model=ClosedEvents)
async def close_many_security_events(
    body: CloseEvents,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Resolve open events recorded before a moment, oldest first, with one reason and one audit record."""
    scope = ("status IN ('open', 'investigating', 'escalated') AND created_at < $1 "
             "AND ($2::text IS NULL OR event_type = $2) AND ($3::text IS NULL OR severity = $3)")
    values = (body.before, body.event_type, body.severity)
    async with acquire_with_tenant(db_client.pool, None, user_id=admin_user.id) as conn:
        await audit_logger.lock_transaction(conn)
        await require_platform_admin_mutation(conn, admin_user.id)
        closed = int((await conn.execute(
            f"""UPDATE security_events SET status = 'resolved', resolved_at = NOW(), resolved_by = $4, resolution_notes = $5
                 WHERE event_id IN (SELECT event_id FROM security_events WHERE {scope}
                                    ORDER BY created_at LIMIT {CLOSE_AT_ONCE} FOR UPDATE SKIP LOCKED)""",
            *values, UUID(str(admin_user.id)), body.reason)).split()[-1])
        remaining = await conn.fetchval(f"SELECT count(*) FROM security_events WHERE {scope}", *values)
        if closed:
            await audit_logger.log_in_transaction(
                conn, event_type=AuditEvent.SUSPICIOUS_ACTIVITY, action="security_events_closed",
                actor_id=admin_user.id, actor_role="platform_admin", resource_type="security_event",
                metadata={"reason": body.reason, "closed": closed, "before": body.before.isoformat(),
                          "event_type": body.event_type, "severity": body.severity})
    return {"closed": closed, "remaining": remaining}


@router.get("/billing-holds", response_model=HeldCalls)
async def list_billing_holds(
    limit: int = Query(100, ge=1, le=200),
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
):
    """Incoming calls whose minutes wait for a staff decision, oldest first."""
    async with acquire_with_tenant(db_client.pool, None) as conn:
        rows = await conn.fetch(
            """SELECT c.id AS call_id, c.tenant_id, t.business_name AS tenant_name, c.created_at,
                      c.duration_seconds, c.billing_hold_reason AS hold_reason
                 FROM calls c JOIN tenants t ON t.id = c.tenant_id
                WHERE c.billing_status = 'held' ORDER BY c.created_at LIMIT $1""", limit)
    return {"items": [dict(row) for row in rows]}
