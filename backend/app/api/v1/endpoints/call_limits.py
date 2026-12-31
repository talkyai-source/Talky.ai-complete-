"""
Call Limits Admin API (Day 7)

Endpoints for managing tenant call limits and partner aggregate limits.

Routes:
    GET  /api/v1/admin/tenants/{tenant_id}/call-limits
    PUT  /api/v1/admin/tenants/{tenant_id}/call-limits
    GET  /api/v1/admin/partners/{partner_id}/limits
    PUT  /api/v1/admin/partners/{partner_id}/limits
    POST /api/v1/admin/dnc
    GET  /api/v1/admin/dnc
    DELETE /api/v1/admin/dnc/{entry_id}
"""

from __future__ import annotations

import re
from datetime import time

from app.core.error_handlers import safe_exception_message

from typing import Any, Dict, List, Optional
from uuid import UUID

from asyncpg import ForeignKeyViolationError
from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field, field_validator, model_validator
from app.api.v1.dependencies import (
    get_db_client,
    require_platform_admin,
    CurrentUser,
    get_audit_logger,
)
from app.core.db_utils import acquire_with_tenant
from app.domain.services.audit_logger import AuditEvent, AuditLogger
from app.domain.services.phone_number_normalizer import validate_country, validate_dial_prefix
from app.core.postgres_adapter import Client

# PLATFORM-WIDE router — platform_admin only. Every route here is an operator
# function over another party's configuration, and a tenant filter would be
# wrong (not merely insufficient) because the target is named in the path:
#
#   * /tenants/{tenant_id}/call-limits — the tenant is an arbitrary PATH param.
#     Beyond the cross-tenant read, letting a tenant_admin PUT their own limits
#     is self-serve quota escalation: the body sets monthly_minutes_allocated
#     and monthly_spend_cap, i.e. a customer could lift their own billing caps.
#   * /partners/{partner_id}/limits — revenue_share_percent and billing
#     min/max. Commercial terms; never customer-writable.
#   * /dnc {POST,GET,DELETE} — the operator DNC surface: tenant_id is a query
#     param where NULL means a GLOBAL suppression, and the DELETE keyed on
#     entry_id alone could remove ANY tenant's (or a global) DNC record, which
#     is a compliance breach. Customers are NOT losing a feature here: the
#     tenant-scoped equivalent lives at /api/v1/dnc (endpoints/dnc.py), which
#     derives the tenant from the caller via _require_tenant().
#   * /call-limits/status — aggregate counts across all tenants.
router = APIRouter(prefix="/admin", tags=["Call Limits Admin (Day 7)"])

logger = __import__("logging").getLogger(__name__)


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------

class TenantCallLimitsSchema(BaseModel):
    """Schema for tenant call limits."""
    calls_per_minute: int = Field(default=60, ge=1, le=10000)
    calls_per_hour: int = Field(default=1000, ge=1, le=100000)
    calls_per_day: int = Field(default=10000, ge=1, le=1000000)
    max_concurrent_calls: int = Field(default=10, ge=1, le=1000)
    max_queue_size: int = Field(default=50, ge=0, le=1000)
    monthly_minutes_allocated: int = Field(default=0, ge=0)
    monthly_minutes_used: int = Field(default=0, ge=0)
    monthly_spend_cap: Optional[float] = Field(default=None, ge=0)
    monthly_spend_used: float = Field(default=0.0, ge=0)
    max_call_duration_seconds: int = Field(default=3600, ge=60, le=14400)
    min_call_interval_seconds: int = Field(default=300, ge=0)
    allowed_country_codes: List[str] = Field(default_factory=list)
    blocked_country_codes: List[str] = Field(default_factory=list)
    blocked_prefixes: List[str] = Field(default_factory=list)
    features_enabled: Dict[str, Any] = Field(default_factory=dict)
    features_disabled: Dict[str, Any] = Field(default_factory=dict)
    respect_business_hours: bool = False
    business_hours_start: Optional[time] = None
    business_hours_end: Optional[time] = None
    business_hours_timezone: str = "UTC"
    is_active: bool = True

    @field_validator("business_hours_start", "business_hours_end", mode="before")
    @classmethod
    def _local_time(cls, value: Any) -> Optional[time]:
        if value is None or (isinstance(value, time) and value.tzinfo is None):
            return value
        # Accept a form value or a time returned by the settings read.
        if not isinstance(value, str) or not re.fullmatch(r"[0-9]{1,2}:[0-9]{2}(?::[0-9]{2}(?:\.[0-9]{1,6})?)?", value):
            raise ValueError("Use a local time such as 09:00")
        hour, rest = value.split(":", 1)
        return time.fromisoformat(hour.zfill(2) + ":" + rest)

    @field_validator("allowed_country_codes", "blocked_country_codes")
    @classmethod
    def _regions(cls, values: List[str]) -> List[str]:
        try:
            return [validate_country(value) for value in values]
        except ValueError as exc:
            raise ValueError("Use a supported two-letter country code") from exc

    @field_validator("blocked_prefixes")
    @classmethod
    def _prefixes(cls, values: List[str]) -> List[str]:
        return [validate_dial_prefix(value) for value in values]

    @model_validator(mode="after")
    def _complete_window(self) -> TenantCallLimitsSchema:
        if self.respect_business_hours:
            import pytz

            if self.business_hours_start is None or self.business_hours_end is None:
                raise ValueError("Both local calling times are required when the schedule is enabled")
            try:
                pytz.timezone(self.business_hours_timezone)
            except pytz.UnknownTimeZoneError as exc:
                raise ValueError("Choose a known fallback time zone") from exc
        return self


class PartnerLimitsSchema(BaseModel):
    """Schema for partner aggregate limits."""
    # The columns are 32-bit integers: a larger number failed in the database.
    max_tenants: int = Field(default=10, ge=1, le=1_000_000_000)
    aggregate_calls_per_minute: int = Field(default=600, ge=1, le=1_000_000_000)
    aggregate_calls_per_hour: int = Field(default=10000, ge=1, le=1_000_000_000)
    aggregate_calls_per_day: int = Field(default=100000, ge=1, le=1_000_000_000)
    aggregate_concurrent_calls: int = Field(default=100, ge=1, le=1_000_000_000)
    revenue_share_percent: float = Field(default=20.0, ge=0, le=100)
    min_billing_amount: float = Field(default=100.0, ge=0)
    max_billing_amount: Optional[float] = Field(default=None, ge=0)
    feature_whitelist: List[str] = Field(default_factory=list)
    feature_blacklist: List[str] = Field(default_factory=list)
    fraud_detection_sensitivity: int = Field(default=50, ge=0, le=100)
    is_active: bool = True

    @model_validator(mode="after")
    def _ordered_periods(self) -> PartnerLimitsSchema:
        if self.aggregate_calls_per_hour < self.aggregate_calls_per_minute:
            raise ValueError("The hourly limit cannot be below the per-minute limit.")
        if self.aggregate_calls_per_day < self.aggregate_calls_per_hour:
            raise ValueError("The daily limit cannot be below the hourly limit.")
        return self


class DncEntrySchema(BaseModel):
    """Schema for DNC entry creation."""
    phone_number: str = Field(..., description="Phone number (will be normalized)")
    source: str = Field(default="manual")
    reason: Optional[str] = None
    expires_at: Optional[str] = None  # ISO format datetime


class DncEntryResponse(BaseModel):
    """Response schema for DNC entry."""
    id: UUID
    phone_number: str
    normalized_number: str
    source: str
    reason: Optional[str]
    expires_at: Optional[str]
    created_at: str


# ---------------------------------------------------------------------------
# Tenant Call Limits Endpoints
# ---------------------------------------------------------------------------

@router.get(
    "/tenants/{tenant_id}/call-limits",
    response_model=Dict[str, Any],
    summary="Get tenant call limits",
    description="Retrieve call limits configuration for a tenant.",
)
async def get_tenant_call_limits(
    tenant_id: UUID,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
):
    """Get call limits for a tenant. Requires admin privileges."""
    async with acquire_with_tenant(db_client.pool, str(tenant_id)) as conn:
        row = await conn.fetchrow(
            """
            SELECT *
            FROM tenant_call_limits
            WHERE tenant_id = $1 AND is_active = TRUE
            ORDER BY effective_from DESC
            LIMIT 1
            """,
            tenant_id,
        )

        plan_calls = None if row else await conn.fetchval(
            "SELECT p.concurrent_calls FROM tenants t JOIN plans p ON p.id = t.plan_id WHERE t.id = $1", tenant_id)

    if not row:
        # What the call guard applies without a saved row: its defaults, with the
        # simultaneous calls of the customer's plan (CallGuard._plan_concurrent_calls).
        standard = TenantCallLimitsSchema()
        if type(plan_calls) is int and 1 <= plan_calls <= 1000:
            standard.max_concurrent_calls = plan_calls
        return {"tenant_id": str(tenant_id), **standard.model_dump(mode="json"), "is_default": True}

    return dict(row)


@router.put(
    "/tenants/{tenant_id}/call-limits",
    response_model=Dict[str, Any],
    summary="Update tenant call limits",
    description="Update or create call limits for a tenant.",
)
async def update_tenant_call_limits(
    tenant_id: UUID,
    limits: TenantCallLimitsSchema,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Update call limits for a tenant. Requires admin privileges."""
    import json

    async with acquire_with_tenant(db_client.pool, str(tenant_id)) as conn:
        # Two first saves have no previous row to lock. Serialize the entire
        # replacement so only one set of restrictions can remain active.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('tenant_call_limits:' || $1::text))",
            str(tenant_id),
        )
        # Deactivate existing limits
        await conn.execute(
            """
            UPDATE tenant_call_limits
            SET is_active = FALSE,
                effective_until = NOW()
            WHERE tenant_id = $1 AND is_active = TRUE
            """,
            tenant_id,
        )

        # Insert new limits
        row = await conn.fetchrow(
            """
            INSERT INTO tenant_call_limits (
                tenant_id,
                calls_per_minute,
                calls_per_hour,
                calls_per_day,
                max_concurrent_calls,
                max_queue_size,
                monthly_minutes_allocated,
                monthly_minutes_used,
                monthly_spend_cap,
                monthly_spend_used,
                max_call_duration_seconds,
                min_call_interval_seconds,
                allowed_country_codes,
                blocked_country_codes,
                blocked_prefixes,
                features_enabled,
                features_disabled,
                respect_business_hours,
                business_hours_start,
                business_hours_end,
                business_hours_timezone,
                is_active
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22)
            RETURNING *
            """,
            tenant_id,
            limits.calls_per_minute,
            limits.calls_per_hour,
            limits.calls_per_day,
            limits.max_concurrent_calls,
            limits.max_queue_size,
            limits.monthly_minutes_allocated,
            limits.monthly_minutes_used,
            limits.monthly_spend_cap,
            limits.monthly_spend_used,
            limits.max_call_duration_seconds,
            limits.min_call_interval_seconds,
            limits.allowed_country_codes,
            limits.blocked_country_codes,
            limits.blocked_prefixes,
            json.dumps(limits.features_enabled),
            json.dumps(limits.features_disabled),
            limits.respect_business_hours,
            limits.business_hours_start,
            limits.business_hours_end,
            limits.business_hours_timezone,
            True,
        )

        # Log the change
        await audit_logger.log(
            event_type=AuditEvent.LIMITS_CHANGED,
            actor_id=admin_user.id,
            actor_type="user",
            tenant_id=str(tenant_id),
            action="call_limits_updated",
            description=f"Call limits updated for tenant {tenant_id}",
            metadata=limits.model_dump(mode="json"),
        )

    return dict(row)


# ---------------------------------------------------------------------------
# Partner Limits Endpoints
# ---------------------------------------------------------------------------

# A partner's limits are kept under its own workspace. A workspace is one when the
# white-label list names it, another workspace points to it, or it is marked so.
_PARTNER_WORKSPACE = """
    SELECT t.business_name
    FROM tenants t
    WHERE t.id = $1 AND (
        t.is_partner
        OR EXISTS (SELECT 1 FROM white_label_partners p WHERE p.tenant_id = t.id)
        OR EXISTS (SELECT 1 FROM tenants c WHERE c.partner_id = t.id)
    )
"""
_NOT_A_PARTNER = "Partner not found"


def _redis_client():
    from app.core.container import get_container

    container = get_container()
    return container.redis if container.is_initialized and container.redis_enabled else None


def _partner_limit_values(row) -> Optional[Dict[str, Any]]:
    return {name: row[name] for name in PartnerLimitsSchema.model_fields} if row else None


async def _forget_cached_partner_limits(partner_id: UUID) -> None:
    """The call guard keeps these for a minute; drop them so a save applies at once."""
    try:
        redis = _redis_client()
        if redis is not None:
            await redis.delete(f"callguard:limits:partner:{partner_id}")
    except Exception as exc:  # noqa: BLE001 - the save is done; the old copy expires by itself
        logger.warning("partner limits cache not cleared: %s", type(exc).__name__)

@router.get(
    "/partners/{partner_id}/limits",
    response_model=Dict[str, Any],
    summary="Get partner limits",
    description="Retrieve aggregate limits for a partner.",
)
async def get_partner_limits(
    partner_id: UUID,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
):
    """Get aggregate limits for a partner. Requires admin privileges."""
    # Partner administration is intentionally platform-wide.
    async with acquire_with_tenant(db_client.pool, None) as conn:
        partner = await conn.fetchrow(_PARTNER_WORKSPACE, partner_id)
        if not partner:
            raise HTTPException(status_code=404, detail=_NOT_A_PARTNER)
        row = await conn.fetchrow(
            """
            SELECT pl.*, t.business_name AS partner_name
            FROM partner_limits pl
            JOIN tenants t ON t.id = pl.partner_id
            WHERE pl.partner_id = $1 AND pl.is_active = TRUE
            """,
            partner_id,
        )

    if not row:
        return {
            "partner_id": str(partner_id),
            "partner_name": partner["business_name"],
            **PartnerLimitsSchema().model_dump(mode="json"),
            "is_default": True,
        }

    return dict(row)


@router.put(
    "/partners/{partner_id}/limits",
    response_model=Dict[str, Any],
    summary="Update partner limits",
    description="Update aggregate limits for a partner.",
)
async def update_partner_limits(
    partner_id: UUID,
    limits: PartnerLimitsSchema,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Update aggregate limits for a partner. Requires admin privileges."""
    values = (
        limits.max_tenants,
        limits.aggregate_calls_per_minute,
        limits.aggregate_calls_per_hour,
        limits.aggregate_calls_per_day,
        limits.aggregate_concurrent_calls,
        limits.revenue_share_percent,
        limits.min_billing_amount,
        limits.max_billing_amount,
        limits.feature_whitelist,
        limits.feature_blacklist,
        limits.fraud_detection_sensitivity,
        limits.is_active,
    )

    # Partner administration is intentionally platform-wide.
    async with acquire_with_tenant(db_client.pool, None) as conn:
        await audit_logger.lock_transaction(conn)
        # partner_limits has no unique key on partner_id, so the former
        # ON CONFLICT (partner_id) upsert failed on every save. Serialise saves
        # per partner and update-or-insert. The feature lists are text[]
        # columns, so they are bound as lists, not JSON strings.
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtext('partner_limits:' || $1::text))",
            str(partner_id),
        )
        if not await conn.fetchrow(_PARTNER_WORKSPACE, partner_id):
            raise HTTPException(status_code=404, detail=_NOT_A_PARTNER)
        before = await conn.fetchrow(
            "SELECT * FROM partner_limits WHERE partner_id = $1 FOR UPDATE", partner_id)
        row = await conn.fetchrow(
            """
            UPDATE partner_limits SET
                max_tenants = $2,
                aggregate_calls_per_minute = $3,
                aggregate_calls_per_hour = $4,
                aggregate_calls_per_day = $5,
                aggregate_concurrent_calls = $6,
                revenue_share_percent = $7,
                min_billing_amount = $8,
                max_billing_amount = $9,
                feature_whitelist = $10,
                feature_blacklist = $11,
                fraud_detection_sensitivity = $12,
                is_active = $13,
                updated_at = NOW()
            WHERE partner_id = $1
            RETURNING *
            """,
            partner_id,
            *values,
        )
        if row is None:
            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO partner_limits (
                        partner_id,
                        max_tenants,
                        aggregate_calls_per_minute,
                        aggregate_calls_per_hour,
                        aggregate_calls_per_day,
                        aggregate_concurrent_calls,
                        revenue_share_percent,
                        min_billing_amount,
                        max_billing_amount,
                        feature_whitelist,
                        feature_blacklist,
                        fraud_detection_sensitivity,
                        is_active
                    )
                    VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)
                    RETURNING *
                    """,
                    partner_id,
                    *values,
                )
            except ForeignKeyViolationError as exc:
                raise HTTPException(status_code=404, detail=_NOT_A_PARTNER) from exc
        # The save and its record are kept together or not at all.
        await audit_logger.log_in_transaction(
            conn,
            event_type=AuditEvent.LIMITS_CHANGED,
            action="partner_limits_updated",
            actor_id=admin_user.id,
            actor_role=admin_user.role,
            tenant_id=partner_id,
            resource_type="partner_limits",
            resource_id=row["id"],
            before_state=_partner_limit_values(before),
            after_state=_partner_limit_values(row),
        )

    await _forget_cached_partner_limits(partner_id)
    return dict(row)


# ---------------------------------------------------------------------------
# DNC List Endpoints
# ---------------------------------------------------------------------------

@router.post(
    "/dnc",
    response_model=DncEntryResponse,
    summary="Add DNC entry",
    description="Add a phone number to the do-not-call list.",
    status_code=status.HTTP_201_CREATED,
)
async def add_dnc_entry(
    entry: DncEntrySchema,
    tenant_id: Optional[UUID] = Query(None, description="Tenant ID (null for global)"),
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Add a phone number to DNC list. Requires admin privileges."""
    from datetime import datetime

    from app.domain.services.dnc_service import normalize_e164_for_storage

    # Normalise through the ONE DNC function -- the same one CallGuard
    # normalises with before querying dnc_entries. This endpoint used to
    # roll its own regex ("+1" only when there were <=10 digits), so an
    # admin-added 7-digit number landed as "+1555 1234" style junk that
    # matched no dial. See phone_number_normalizer's DNC INVARIANT.
    try:
        normalized = normalize_e164_for_storage(entry.phone_number)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=safe_exception_message(exc, 'The request could not be completed.')) from exc

    # Parse expires_at
    expires = None
    if entry.expires_at:
        try:
            expires = datetime.fromisoformat(entry.expires_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="The end date is not a valid date.") from exc

    # The one DNC writer (a NULL tenant_id is the platform-wide list). This
    # endpoint used to upsert on (tenant_id, normalized_number); migration 0061
    # replaced that constraint with partial indexes per source, so every call
    # failed with "no unique or exclusion constraint matching the ON CONFLICT".
    from app.domain.services.dnc_service import DNCService

    saved = await DNCService(db_client.pool).add(
        tenant_id=str(tenant_id) if tenant_id is not None else None,
        e164=normalized,
        source=entry.source,
        reason=entry.reason,
        expires_at=expires,
        added_by=str(admin_user.id) if getattr(admin_user, "id", None) else None,
        # QA F12-10: audited in the same transaction, like the tenant route.
        audit=audit_logger,
        actor_role=getattr(admin_user, "role", None),
    )

    return DncEntryResponse(
        id=saved.id,
        phone_number=saved.normalized_number,
        normalized_number=saved.normalized_number,
        source=saved.source,
        reason=saved.reason,
        expires_at=saved.expires_at.isoformat() if saved.expires_at else None,
        created_at=saved.created_at.isoformat() if saved.created_at else None,
    )


@router.get(
    "/dnc",
    response_model=List[DncEntryResponse],
    summary="List DNC entries",
    description="Get DNC list entries for a tenant or global.",
)
async def list_dnc_entries(
    tenant_id: Optional[UUID] = Query(None),
    phone_number: Optional[str] = Query(None),
    limit: int = Query(100, ge=1, le=200),
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
):
    """List DNC entries. Requires admin privileges."""
    query = """
        SELECT *
        FROM dnc_entries
        WHERE (tenant_id = $1 OR tenant_id IS NULL)
    """
    params = [tenant_id]

    if phone_number:
        # Normalize search number
        import re
        digits = re.sub(r"\D", "", phone_number)
        query += f" AND normalized_number LIKE ${len(params) + 1}"
        params.append(f"%{digits}%")

    query += " ORDER BY created_at DESC"
    query += f" LIMIT ${len(params) + 1}"
    params.append(limit)

    # The explicit predicate deliberately combines a tenant's rows with the
    # platform-wide tenant_id=NULL list, so this platform-admin query must see
    # both scopes even when tenant_id is supplied.
    async with acquire_with_tenant(db_client.pool, None) as conn:
        rows = await conn.fetch(query, *params)

    return [
        DncEntryResponse(
            id=r["id"],
            phone_number=r["phone_number"],
            normalized_number=r["normalized_number"],
            source=r["source"],
            reason=r["reason"],
            expires_at=r["expires_at"].isoformat() if r["expires_at"] else None,
            created_at=r["created_at"].isoformat(),
        )
        for r in rows
    ]


@router.delete(
    "/dnc/{entry_id}",
    summary="Remove DNC entry",
    description="Remove a phone number from the DNC list.",
    status_code=status.HTTP_204_NO_CONTENT,
)
async def remove_dnc_entry(
    entry_id: UUID,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Remove a DNC entry. Requires admin privileges.

    QA F12-10: the removal and its audit row (the removed number included)
    commit together; this alias used to delete with no trace.
    """
    from app.domain.services.dnc_service import DNCService

    removed = await DNCService(db_client.pool).remove_any(
        entry_id=str(entry_id),
        audit=audit_logger,
        actor_id=str(admin_user.id) if getattr(admin_user, "id", None) else None,
        actor_role=getattr(admin_user, "role", None),
    )
    if not removed:
        raise HTTPException(status_code=404, detail="DNC entry not found")


# ---------------------------------------------------------------------------
# Utility Endpoints
# ---------------------------------------------------------------------------

@router.get(
    "/call-limits/status",
    response_model=Dict[str, Any],
    summary="Get call limits system status",
    description="Get overview of call limits and usage across all tenants.",
)
async def get_call_limits_status(
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
):
    """Get call limits system status. Requires admin privileges."""
    """Get system-wide call limits status."""
    # This dashboard intentionally aggregates all tenants.
    async with acquire_with_tenant(db_client.pool, None) as conn:
        # Count tenants with custom limits
        custom_limits_count = await conn.fetchval(
            "SELECT COUNT(DISTINCT tenant_id) FROM tenant_call_limits WHERE is_active = TRUE"
        )

        # Count partners with limits
        partner_limits_count = await conn.fetchval(
            "SELECT COUNT(*) FROM partner_limits WHERE is_active = TRUE"
        )

        # Count DNC entries
        dnc_count = await conn.fetchval(
            "SELECT COUNT(*) FROM dnc_entries"
        )

        # Recent guard decisions
        recent_decisions = await conn.fetch(
            """
            SELECT
                decision,
                COUNT(*) as count
            FROM call_guard_decisions
            WHERE created_at > NOW() - INTERVAL '1 hour'
            GROUP BY decision
            """
        )

    return {
        "tenants_with_custom_limits": custom_limits_count,
        "partners_with_limits": partner_limits_count,
        "dnc_entries": dnc_count,
        "recent_decisions": {r["decision"]: r["count"] for r in recent_decisions},
    }
