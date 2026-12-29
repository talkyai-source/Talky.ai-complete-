"""Staff search for one AppSumo license by its exact key or code. Every search is recorded."""
from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.api.v1.appsumo_responses import LookupResponse
from app.api.v1.dependencies import CurrentUser, get_audit_logger, get_db_client, require_platform_admin
from app.core.config import Settings, get_settings
from app.core.db_utils import acquire_with_tenant
from app.core.postgres_adapter import Client
from app.domain.services.appsumo.licenses import DealError
from app.domain.services.appsumo.lookup import find_license, reference_digest
from app.domain.services.audit_logger import AuditEvent, AuditLogger

from .payment_reviews import _session

router = APIRouter()


class LicenseSearch(BaseModel):
    """In the body, never the address: web servers record addresses."""

    model_config = ConfigDict(extra="forbid")
    license_key: SecretStr = Field(min_length=1, max_length=64, description="The full license key or redemption code.")


@router.post("/billing/appsumo/lookup", response_model=LookupResponse)
async def appsumo_lookup(
    body: LicenseSearch, request: Request, response: Response,
    user: CurrentUser = Depends(require_platform_admin),
    db: Client = Depends(get_db_client),
    audit: AuditLogger = Depends(get_audit_logger),
    settings: Settings = Depends(get_settings),
):
    """Return the workspace that holds this license. No result leaves without its audit record."""
    response.headers["Cache-Control"] = "no-store"
    if not settings.appsumo_enabled:
        return {"enabled": False}
    try:
        digest = reference_digest(body.license_key.get_secret_value(), settings.appsumo_product_id)
    except DealError:
        raise HTTPException(422, "Enter the full license key or redemption code.") from None
    try:
        async with asyncio.timeout(8), acquire_with_tenant(db.pool, None, user_id=user.id, timeout=3) as conn:
            await audit.lock_transaction(conn)
            await _session(conn, request, user)
            match = await find_license(conn, digest)
            await audit.log_in_transaction(
                conn, event_type=AuditEvent.RECORD_VIEWED, action="appsumo_license_lookup",
                actor_id=user.id, actor_role="platform_admin", resource_type="appsumo_license",
                metadata={
                    "found": match is not None, "reference_digest": digest.hex()[:16],
                    "workspace_id": match["tenant_id"] if match else None,
                },
            )
        return {"enabled": True, "match": match}
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Unable to search license records. Please try again.") from None
