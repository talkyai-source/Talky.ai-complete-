"""
Emergency Access API Endpoints

Break-glass dual-control access for critical incidents.
"""
from datetime import datetime
from typing import Literal, Optional
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field

from app.api.v1.dependencies import (
    CurrentUser,
    get_audit_logger,
    get_current_user,
    get_emergency_access,
    require_permissions,
    require_platform_admin,
)
from app.core.security.emergency_access import (
    OPENABLE_ACCESS,
    SECOND_STEP_RESET,
    EmergencyAccess,
    EmergencyScenario,
    public_access,
    reset_subject,
)
from app.core.security.second_step_reset import ResetRefused, reset_second_step, subject_details
from app.core.security.rbac import UserRole, normalize_role
from app.core.error_handlers import safe_exception_message
from app.domain.services.audit_logger import AuditEvent, AuditLogger

router = APIRouter(prefix="/admin/emergency", tags=["Emergency Access"])


class EmergencyRequest(BaseModel):
    """Emergency access request"""
    scenario: EmergencyScenario
    justification: str = Field(..., min_length=20)
    requested_access: list[str]
    subject_user_id: Optional[UUID] = None  # the locked-out colleague


class EmergencyResetRequest(BaseModel):
    """Use of an emergency session to reset a colleague's second sign-in step"""
    session_token: str = Field(..., min_length=1, max_length=200)


class EmergencyResetResponse(BaseModel):
    reset: bool
    subject_user_id: str
    sessions_signed_out: int
    next_step: str


class EmergencyApproveRequest(BaseModel):
    """Emergency approval request"""
    # sms / email / in_person are not implemented: only a TOTP code is verified.
    method: Literal["totp"] = "totp"
    verification_code: Optional[str] = None


class EmergencyDenyRequest(BaseModel):
    """Emergency deny request"""
    reason: str


class EmergencyReviewRequest(BaseModel):
    """Emergency review request"""
    notes: str


@router.post("/request")
async def request_emergency_access(
    data: EmergencyRequest,
    current_user: dict = Depends(require_permissions(["emergency:request"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Request emergency break-glass access"""
    try:
        request = await emergency_access.request(
            requestor_id=current_user["id"],
            scenario=data.scenario,
            justification=data.justification,
            required_access=data.requested_access,
            subject_user_id=data.subject_user_id,
        )
    except ResetRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    await audit_logger.log(
        event_type=AuditEvent.EMERGENCY_ACCESS_REQUESTED,
        action="emergency_access_requested",
        actor_id=current_user["id"],
        resource_type="emergency_request",
        resource_id=request.request_id,
        metadata={
            "scenario": data.scenario.value,
            "requested_access": data.requested_access,
            **({"subject_user_id": str(data.subject_user_id)} if data.subject_user_id else {}),
        },
    )

    return {
        "request_id": request.request_id,
        "status": request.status.value,
        "approvals_required": request.approvers_required,
        "expires_at": request.expires_at,
    }


@router.post("/{request_id}/approve")
async def approve_emergency_request(
    request_id: UUID,
    data: EmergencyApproveRequest,
    current_user: dict = Depends(require_permissions(["emergency:approve"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Approve an emergency access request"""
    try:
        result = await emergency_access.approve(
            request_id=request_id,
            approver_id=current_user["id"],
            method=data.method,
            verification_code=data.verification_code,
            approver_email=current_user["email"],
        )
    except ValueError as exc:
        # A refused approval (wrong/used code, no MFA, own request, ...) is a
        # client error; the message never echoes the submitted code. The
        # failed attempt itself is recorded by EmergencyAccess in login_attempts
        # (what feeds the sign-in lockout); the audit trail gets it here too.
        await audit_logger.log(
            event_type=AuditEvent.EMERGENCY_ACCESS_APPROVED,  # same trail as deny
            action="emergency_access_approval_refused",
            actor_id=current_user["id"],
            resource_type="emergency_request",
            resource_id=request_id,
            metadata={"reason": str(exc)},
        )
        # The reason stays in the audit entry above and in the correlated server
        # log; the client gets a fixed sentence (exception text never leaves).
        raise HTTPException(
            status_code=400,
            detail=safe_exception_message(exc, "The approval was refused."),
        ) from exc

    if result["fully_approved"]:
        await audit_logger.log(
            event_type=AuditEvent.EMERGENCY_ACCESS_APPROVED,
            action="emergency_access_approved",
            actor_id=current_user["id"],
            resource_type="emergency_request",
            resource_id=request_id,
            metadata={"approvals_received": result["approvals_received"]},
        )

    return result


@router.post("/{request_id}/deny")
async def deny_emergency_request(
    request_id: UUID,
    data: EmergencyDenyRequest,
    current_user: dict = Depends(require_permissions(["emergency:approve"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Deny an emergency access request"""
    result = await emergency_access.deny(
        request_id=request_id,
        denied_by=current_user["id"],
        reason=data.reason,
    )
    if not result["denied"]:
        if await emergency_access.get_request(request_id):
            raise HTTPException(status_code=409, detail="This request is already closed or in use, so it cannot be denied.")
        raise HTTPException(status_code=404, detail="Request not found")

    await audit_logger.log(
        event_type=AuditEvent.EMERGENCY_ACCESS_APPROVED,  # Re-using for audit trail
        action="emergency_access_denied",
        actor_id=current_user["id"],
        resource_type="emergency_request",
        resource_id=request_id,
        metadata={"denial_reason": data.reason},
    )

    return result


@router.post("/{request_id}/session")
async def create_emergency_session(
    request_id: UUID,
    current_user: dict = Depends(require_permissions(["emergency:request"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Create emergency access session after approval"""
    # Verify requestor is the one who created the request
    request = await emergency_access.get_request(request_id)
    if not request:
        raise HTTPException(status_code=404, detail="Request not found")

    if str(request.requestor_id) != current_user["id"]:
        raise HTTPException(status_code=403, detail="Only the requestor can create the session")

    try:
        session = await emergency_access.create_session(request_id=request_id)
    except ValueError as exc:
        # Not approved / expired / already created: a client error, not a 500.
        conflict = "already created" in str(exc)
        raise HTTPException(
            status_code=409 if conflict else 400,
            detail=safe_exception_message(exc, "The emergency session could not be created."),
        ) from exc

    await audit_logger.log(
        event_type=AuditEvent.EMERGENCY_ACCESS_USED,
        action="emergency_session_created",
        actor_id=current_user["id"],
        resource_type="emergency_request",
        resource_id=request_id,
        metadata={"session_expires": session.expires_at},
    )

    return {
        "session_token": session.session_token,
        "expires_at": session.expires_at,
        "permissions": public_access(request.scenario.value, session.permissions),
        "warning": "This session is audited - all actions will be logged",
    }


@router.post("/{request_id}/reset-second-step", response_model=EmergencyResetResponse)
async def reset_colleague_second_step(
    request_id: UUID,
    data: EmergencyResetRequest,
    current_user: CurrentUser = Depends(require_platform_admin),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Switch off a locked-out colleague's second sign-in step, once per approved session."""
    try:
        result = await reset_second_step(
            emergency_access.db_pool, audit_logger, request_id=request_id,
            actor_id=current_user.id, session_token=data.session_token,
        )
    except ResetRefused as exc:
        # The transaction changed nothing; the attempt is still worth a record.
        await audit_logger.log(
            event_type=AuditEvent.EMERGENCY_ACCESS_USED,
            action="second_step_reset_refused",
            actor_id=current_user.id,
            resource_type="emergency_request",
            resource_id=request_id,
            metadata={"reason": exc.message},
        )
        raise HTTPException(status_code=exc.status_code, detail=exc.message) from exc

    # With the mandatory staff rule on, setup is open to them for this day only (setup_is_open).
    return {**result, "next_step": "They set up a new second step at their next sign-in, within 24 hours."}


async def _subjects(emergency_access: EmergencyAccess, requests: list) -> dict:
    ids = {reset_subject(r.scenario.value, r.requested_access) for r in requests} - {None}
    return await subject_details(emergency_access.db_pool, ids) if ids else {}


def _what_it_opens(request, subjects: dict) -> dict:
    subject = reset_subject(request.scenario.value, request.requested_access)
    person = subjects.get(subject, {})
    return {
        "opens": OPENABLE_ACCESS[SECOND_STEP_RESET] if subject else None,
        "subject_name": person.get("name"),
        "subject_email": person.get("email"),
    }


@router.delete("/{request_id}/session")
async def terminate_emergency_session(
    request_id: UUID,
    reason: str = Query("Session completed", description="Reason for termination"),
    current_user: dict = Depends(require_permissions(["emergency:request", "emergency:admin"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Terminate an emergency session early"""
    found = await emergency_access.terminate_session(
        request_id=request_id,
        terminated_by=current_user["id"],
        reason=reason,
    )
    if not found:
        if await emergency_access.get_request(request_id):
            raise HTTPException(status_code=409, detail="There is no running session to end.")
        raise HTTPException(status_code=404, detail="Request not found")

    await audit_logger.log(
        event_type=AuditEvent.EMERGENCY_ACCESS_USED,
        action="emergency_session_terminated",
        actor_id=current_user["id"],
        resource_type="emergency_request",
        resource_id=request_id,
        metadata={"termination_reason": reason},
    )

    return {"terminated": True}


@router.get("/requests")
async def list_emergency_requests(
    status: Optional[str] = Query(None, enum=["pending", "approved", "denied", "expired", "used"]),
    current_user: dict = Depends(require_permissions(["emergency:admin"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
):
    """List emergency access requests, newest first (admin only)"""
    if status == "pending":
        requests = await emergency_access.get_pending_requests()
    else:
        requests = await emergency_access.get_requests(status)

    subjects = await _subjects(emergency_access, requests)

    return {
        "requests": [
            {
                "request_id": r.request_id,
                "requestor_id": r.requestor_id,
                "scenario": r.scenario.value,
                "justification": r.justification,
                "requested_access": public_access(r.scenario.value, r.requested_access),
                **_what_it_opens(r, subjects),
                "status": r.status.value,
                "created_at": r.created_at,
                "approvals": len(r.approvals),
                "approvers_required": r.approvers_required,
            }
            for r in requests
        ]
    }


@router.get("/{request_id}")
async def get_emergency_request(
    request_id: UUID,
    current_user: dict = Depends(require_permissions(["emergency:read"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
):
    """Get emergency request details"""
    request = await emergency_access.get_request(request_id)

    if not request:
        raise HTTPException(status_code=404, detail="Request not found")

    # Only requestor, admins, and whoever may approve it: nobody should approve a reason they cannot read
    is_requestor = str(request.requestor_id) == current_user["id"]
    is_approver = str(current_user["id"]) in [str(a.approver_id) for a in request.approvals]
    is_admin = (normalize_role(current_user["role"]) == UserRole.PLATFORM_ADMIN
                or current_user.has_permission("emergency:admin")
                or current_user.has_permission("emergency:approve"))

    if not (is_requestor or is_approver or is_admin):
        raise HTTPException(status_code=403, detail="Cannot view this request")

    subjects = await _subjects(emergency_access, [request])

    return {
        "request_id": request.request_id,
        "requestor_id": request.requestor_id,
        "scenario": request.scenario.value,
        "justification": request.justification,
        "requested_access": public_access(request.scenario.value, request.requested_access),
        **_what_it_opens(request, subjects),
        "status": request.status.value,
        "approvals": [
            {
                "approver_id": a.approver_id,
                "approved_at": a.approved_at,
                "method": a.method,
            }
            for a in request.approvals
        ],
        "approvers_required": request.approvers_required,
        "created_at": request.created_at,
        "approved_at": request.approved_at,
        "expires_at": request.expires_at,
        "session_created_at": request.session_created_at,
        "session_terminated_at": request.session_terminated_at,
        "actions_taken": request.actions_taken,
        "reviewed_at": request.reviewed_at,
        "review_notes": request.review_notes,
    }


@router.post("/{request_id}/review")
async def complete_emergency_review(
    request_id: UUID,
    data: EmergencyReviewRequest,
    current_user: dict = Depends(require_permissions(["emergency:admin"])),
    emergency_access: EmergencyAccess = Depends(get_emergency_access),
    audit_logger: AuditLogger = Depends(get_audit_logger),
):
    """Complete post-incident review"""
    found = await emergency_access.complete_review(
        request_id=request_id,
        reviewed_by=current_user["id"],
        notes=data.notes,
    )
    if not found:
        if await emergency_access.get_request(request_id):
            raise HTTPException(status_code=409, detail="This request is still waiting, so there is nothing to review yet.")
        raise HTTPException(status_code=404, detail="Request not found")

    await audit_logger.log(
        event_type=AuditEvent.EMERGENCY_ACCESS_USED,
        action="emergency_review_completed",
        actor_id=current_user["id"],
        resource_type="emergency_request",
        resource_id=request_id,
    )

    return {"review_completed": True}
