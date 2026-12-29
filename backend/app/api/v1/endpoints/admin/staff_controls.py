"""Staff actions on one customer: change the plan, pause or stop a campaign, set up a phone line.

Campaign and line actions run the customer's own handlers for the customer's workspace, so
staff and customer share one behaviour. A plan change never charges or refunds anyone, and is
refused while Stripe, PayPal or an AppSumo license decides the plan.
"""
import logging
from dataclasses import replace
from datetime import datetime
from typing import Any, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.v1.dependencies import (
    CurrentUser,
    get_audit_logger,
    get_db_client,
    require_platform_admin,
)
from app.api.v1.endpoints import campaigns as customer_campaigns
from app.api.v1.endpoints.telephony_sip import trunks as customer_trunks
from app.api.v1.endpoints.telephony_sip.schemas import SIPTrunkCreateRequest, SIPTrunkResponse
from app.api.v1.validation import ResourceUUID
from app.core.db_utils import acquire_with_tenant
from app.core.postgres_adapter import Client
from app.core.security.platform_admin_guard import require_platform_admin_mutation
from app.domain.services import paypal_subscriptions as paypal
from app.domain.services.appsumo import is_private_plan
from app.domain.services.audit_logger import AuditEvent, AuditLogger
from app.domain.services.billing_checkout import apply_plan_allocation
from app.domain.services.billing_mode import TEAM_ONLY_PLAN_IDS
from app.domain.services.subscription_status import (
    ACTIVE,
    CANCELLED,
    INACTIVE,
    SUSPENDED,
    canonical,
)

from .tenants import _check_version, _lock_operator_write, _mutation_receipt

logger = logging.getLogger(__name__)
router = APIRouter()

_TENANT = ("SELECT id, subscription_status, plan_id, minutes_allocated, calling_rules, updated_at, "
           "stripe_subscription_id FROM tenants WHERE id = $1")
# Whoever is asked first decides the plan; each entry is (query, code, message).
_PLAN_OWNERS = (
    (paypal._Q_STRIPE_SUB_EXISTS, "plan_managed_by_stripe",
     "Stripe manages this customer's plan. Change or cancel the subscription there first."),
    (paypal._Q_HAS_LIVE, "plan_managed_by_paypal",
     "PayPal manages this customer's plan. Cancel the subscription there first."),
    (paypal._Q_STRIPE_ATTEMPT_EXISTS, "checkout_in_progress",
     "This customer has a checkout in progress. Try again when it has finished or expired."),
)


class StaffReason(BaseModel):
    model_config = ConfigDict(extra="forbid")
    reason: str = Field(min_length=3, max_length=500)

    @field_validator("reason", mode="before")
    @classmethod
    def _trimmed(cls, value):
        return value.strip() if isinstance(value, str) else value


class PlanChange(StaffReason):
    plan_id: str = Field(min_length=1, max_length=50)
    # Null is for an old workspace that has no change time; leaving it out is refused.
    expected_updated_at: Optional[datetime] = Field(...)


class StaffPlan(BaseModel):
    id: str
    name: str
    price: float
    billing_period: Optional[str] = None
    minutes: int
    agents: Optional[int] = None
    concurrent_calls: Optional[int] = None
    billing_model: Optional[str] = None


class StaffPlans(BaseModel):
    items: list[StaffPlan]


class PlanChanged(BaseModel):
    id: str
    detail: str
    changed: bool
    status: Optional[str] = None
    updated_at: Optional[datetime] = None
    minutes_allocated: Optional[int] = None
    max_concurrent_calls: Optional[int] = None
    audit_event_id: Optional[str] = None
    audit_reference_short: Optional[str] = None


class CampaignEnded(BaseModel):
    message: str
    campaign: Optional[dict[str, Any]] = None
    termination_summary: Optional[dict[str, Any]] = None


def _offered(plan_id: str) -> bool:
    return not is_private_plan(plan_id) and plan_id not in TEAM_ONLY_PLAN_IDS


@router.get("/plans", response_model=StaffPlans)
async def list_assignable_plans(
    admin_user: CurrentUser = Depends(require_platform_admin), db_client: Client = Depends(get_db_client),
):
    """The plans staff can give a customer. AppSumo tiers and team-only plans are not among them."""
    async with acquire_with_tenant(db_client.pool, None, user_id=admin_user.id) as conn:
        rows = await conn.fetch(
            "SELECT id, name, price, billing_period, minutes, agents, concurrent_calls, billing_model "
            "FROM plans ORDER BY price, id")
    return {"items": [{**dict(row), "price": float(row["price"])} for row in rows if _offered(row["id"])]}


@router.post("/tenants/{tenant_id}/plan", response_model=PlanChanged)
async def change_tenant_plan(
    tenant_id: UUID, body: PlanChange,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Give a customer another plan without a charge. Bought minutes stay; a new month starts now."""
    try:
        async with acquire_with_tenant(db_client.pool, None) as conn:
            await _lock_operator_write(conn, audit_logger, admin_user)
            current = await conn.fetchrow(_TENANT + " FOR UPDATE", tenant_id)
            if not current:
                raise HTTPException(status_code=404, detail="Tenant not found")
            if current["plan_id"] == body.plan_id:
                return _mutation_receipt(current, detail="The customer already has this plan", changed=False)
            _check_version(current, body.expected_updated_at)
            plan = await conn.fetchrow(
                "SELECT id, name, minutes, billing_model FROM plans WHERE id = $1", body.plan_id)
            if not plan or not _offered(body.plan_id):
                raise HTTPException(status_code=400, detail="This plan is not available.")
            prepaid = plan["billing_model"] == "prepaid"
            # 0 minutes means "unlimited" to the meter on every plan that is not prepaid.
            if not prepaid and plan["minutes"] <= 0:
                raise HTTPException(status_code=409, detail="This plan has no monthly minutes set.")
            await _refuse_managed_plan(conn, current)

            status = canonical(current["subscription_status"])
            if status not in (SUSPENDED, CANCELLED):
                status = INACTIVE if prepaid else ACTIVE
            # Before plan_id changes: the running month is closed against the old plan.
            await apply_plan_allocation(conn, tenant_id, plan["minutes"])
            saved = await conn.fetchrow(
                "UPDATE tenants SET plan_id = $2, subscription_status = $3, "
                "updated_at = GREATEST(clock_timestamp(), updated_at + INTERVAL '1 microsecond') "
                "WHERE id = $1 AND stripe_subscription_id IS NULL "
                "RETURNING id, subscription_status, plan_id, minutes_allocated, calling_rules, updated_at",
                tenant_id, body.plan_id, status)
            if not saved:
                raise RuntimeError("Tenant plan was not persisted")
            receipt = await audit_logger.log_in_transaction(
                conn, event_type=AuditEvent.BILLING_UPDATED, action="tenant_plan_changed",
                actor_id=admin_user.id, actor_role="platform_admin", tenant_id=tenant_id,
                resource_type="tenant", resource_id=tenant_id,
                before_state=dict(current), after_state=dict(saved), metadata={"reason": body.reason})
            payload = _mutation_receipt(
                saved, detail=f"Plan changed to {plan['name']}", changed=True, audit_event_id=receipt)
        return payload
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("Staff plan change was not confirmed")
        raise HTTPException(
            status_code=503, detail="Plan change was not confirmed. Refresh and review before retrying.") from exc


async def _refuse_managed_plan(conn, tenant) -> None:
    owner = None
    if is_private_plan(tenant["plan_id"]):
        owner = ("plan_managed_by_appsumo", "An AppSumo license decides this customer's plan. "
                                            "It changes when the buyer changes the tier in AppSumo.")
    elif tenant["stripe_subscription_id"] is not None:
        owner = _PLAN_OWNERS[0][1:]
    else:
        for query, *found in _PLAN_OWNERS:
            if await conn.fetchval(query, str(tenant["id"])):
                owner = tuple(found)
                break
    if owner:
        raise HTTPException(status_code=409, detail={"code": owner[0], "message": owner[1]})


async def _customer_of(db_client, admin_user, audit_logger, *, query, resource_id, missing,
                       resource_type, action, reason) -> CurrentUser:
    """Record who asked and why, then return the staff member acting inside the customer's workspace."""
    async with acquire_with_tenant(db_client.pool, None, user_id=admin_user.id) as conn:
        await audit_logger.lock_transaction(conn)
        await require_platform_admin_mutation(conn, admin_user.id)
        tenant_id = await conn.fetchval(query, UUID(str(resource_id)))
        if tenant_id is None:
            raise HTTPException(status_code=404, detail=missing)
        await audit_logger.log_in_transaction(
            conn, event_type=AuditEvent.CROSS_TENANT_ACCESS, action=action,
            actor_id=admin_user.id, actor_role="platform_admin", tenant_id=tenant_id,
            resource_type=resource_type, resource_id=resource_id, metadata={"reason": reason})
    return replace(admin_user, tenant_id=str(tenant_id))


async def _campaign_customer(db_client, admin_user, audit_logger, campaign_id, action, reason):
    return await _customer_of(
        db_client, admin_user, audit_logger, resource_id=campaign_id, missing="Campaign not found",
        query="SELECT tenant_id FROM campaigns WHERE id = $1 AND status <> 'deleted'",
        resource_type="campaign", action=action, reason=reason)


@router.post("/campaigns/{campaign_id}/pause", response_model=CampaignEnded)
async def pause_customer_campaign(
    campaign_id: ResourceUUID, body: StaffReason, request: Request,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Pause one customer's campaign. Like the customer's own button, this ends its live calls."""
    customer = await _campaign_customer(
        db_client, admin_user, audit_logger, campaign_id, "staff_campaign_pause_requested", body.reason)
    return await customer_campaigns.pause_campaign(campaign_id, request, current_user=customer, db_client=db_client)


@router.post("/campaigns/{campaign_id}/stop", response_model=CampaignEnded)
async def stop_customer_campaign(
    campaign_id: ResourceUUID, body: StaffReason,
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Stop one customer's campaign. Its live calls end; waiting contacts stay in the campaign."""
    customer = await _campaign_customer(
        db_client, admin_user, audit_logger, campaign_id, "staff_campaign_stop_requested", body.reason)
    return await customer_campaigns.stop_campaign(
        campaign_id, clear_queue=False, current_user=customer, db_client=db_client)


@router.post("/tenants/{tenant_id}/sip-trunks", response_model=SIPTrunkResponse, status_code=201)
async def add_customer_line(
    tenant_id: UUID, payload: SIPTrunkCreateRequest, request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=255),
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Add a phone line to a customer's workspace, switched off until it is activated."""
    customer = await _customer_of(
        db_client, admin_user, audit_logger, resource_id=tenant_id, missing="Tenant not found",
        query="SELECT id FROM tenants WHERE id = $1", resource_type="tenant",
        action="staff_line_add_requested", reason="Phone line set up by staff")
    return await customer_trunks.create_sip_trunk(
        payload, request, idempotency_key=idempotency_key, x_request_id=None,
        current_user=customer, db_pool=db_client.pool, audit_logger=audit_logger)


async def _switch_line(trunk_id, active, body, request, idempotency_key, admin_user, db_client, audit_logger):
    customer = await _customer_of(
        db_client, admin_user, audit_logger, resource_id=trunk_id, missing="Phone line not found",
        query="SELECT tenant_id FROM tenant_sip_trunks WHERE id = $1 AND deleted_at IS NULL",
        resource_type="sip_trunk", reason=body.reason,
        action="staff_line_activate_requested" if active else "staff_line_deactivate_requested")
    switch = customer_trunks.activate_sip_trunk if active else customer_trunks.deactivate_sip_trunk
    return await switch(
        trunk_id, request, idempotency_key=idempotency_key, x_request_id=None,
        current_user=customer, db_pool=db_client.pool, audit_logger=audit_logger)


@router.post("/sip-trunks/{trunk_id}/activate", response_model=SIPTrunkResponse)
async def activate_customer_line(
    trunk_id: UUID, body: StaffReason, request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=255),
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    return await _switch_line(trunk_id, True, body, request, idempotency_key, admin_user, db_client, audit_logger)


@router.post("/sip-trunks/{trunk_id}/deactivate", response_model=SIPTrunkResponse)
async def deactivate_customer_line(
    trunk_id: UUID, body: StaffReason, request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=8, max_length=255),
    admin_user: CurrentUser = Depends(require_platform_admin),
    db_client: Client = Depends(get_db_client),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    return await _switch_line(trunk_id, False, body, request, idempotency_key, admin_user, db_client, audit_logger)
