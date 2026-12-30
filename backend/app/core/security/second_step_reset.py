"""The one thing an emergency session opens: resetting a locked-out colleague's
second sign-in step, asked by one staff member and approved by another.

The password is not touched. Passkeys are not touched.
"""
import hashlib
import hmac
import json
from datetime import datetime, timezone
from uuid import UUID

from fastapi import HTTPException

from app.core.db_utils import acquire_with_tenant
from app.core.security.credential_issuance import lock_user_credential_issuance
from app.core.security.emergency_access import (
    SECOND_STEP_RESET,
    EmergencyAccess,
    EmergencyScenario,
    EmergencyStatus,
    reset_subject,
)
from app.core.security.platform_admin_guard import lock_user_administration, require_current_platform_admin
from app.core.security.principal import PrincipalUnavailable, load_current_principal
from app.core.security.recovery import invalidate_all_codes
from app.core.security.refresh_tokens import revoke_all_user_refresh_tokens
from app.core.security.sessions import revoke_all_user_sessions
from app.domain.services.audit_logger import AuditEvent


SETUP_OPEN_HOURS = 24


class ResetRefused(ValueError):
    """A refusal whose message is a fixed sentence that is safe to show."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


async def _staff(conn, user_id) -> dict | None:
    """The person, only while they are an active platform admin."""
    try:
        principal = await load_current_principal(conn, user_id)
    except PrincipalUnavailable:
        return None
    return principal if principal["role"] == "platform_admin" else None


async def plan_reset_request(
    pool, scenario: str, requester_id: UUID, access: list[str], subject_id: UUID | None,
) -> tuple[list[str], int]:
    """Check a new lockout request; return the access to store and the approvals it needs."""
    if scenario != EmergencyScenario.PLATFORM_ADMIN_LOCKOUT.value:
        raise ResetRefused(400, "Only a platform admin lockout names a colleague.")
    if access != [SECOND_STEP_RESET] or subject_id is None:
        raise ResetRefused(400, "Choose the locked-out colleague. A lockout request can only reset their second sign-in step.")
    if subject_id == requester_id:
        raise ResetRefused(400, "You cannot ask to reset your own second sign-in step.")

    async with acquire_with_tenant(pool, None) as conn:
        if not await _staff(conn, requester_id):
            raise ResetRefused(403, "Only a platform admin can ask for this.")
        if not await _staff(conn, subject_id):
            raise ResetRefused(400, "The colleague must be an active platform admin.")
        approvers = await conn.fetchval(
            "SELECT count(*) FROM user_profiles up JOIN user_mfa m ON m.user_id = up.id AND m.enabled "
            "WHERE up.role = 'platform_admin' AND up.is_active AND up.is_verified "
            "AND up.id <> $1 AND up.id <> $2",
            requester_id, subject_id,
        )
    if not approvers:
        raise ResetRefused(409, "No other platform admin with a second sign-in step could approve this.")
    # Two when two exist. A team of three with one locked out has only one left.
    return [f"{SECOND_STEP_RESET}:{subject_id}"], min(approvers, 2)


async def subject_details(pool, ids: set[UUID]) -> dict[UUID, dict]:
    """Name and e-mail of the colleagues named in requests, so an approver sees who it is."""
    async with acquire_with_tenant(pool, None) as conn:
        rows = await conn.fetch(
            "SELECT id, name, email FROM user_profiles WHERE id = ANY($1::uuid[])", list(ids))
    return {row["id"]: {"name": row["name"], "email": row["email"]} for row in rows}


async def reset_second_step(pool, audit, *, request_id: UUID, actor_id: str, session_token: str) -> dict:
    """Use the emergency session. Everything happens in one transaction or not at all."""
    async with acquire_with_tenant(pool, None) as conn:
        # Same order as the other staff actions: audit chain, staff authority, rows.
        await audit.lock_transaction(conn)
        await lock_user_administration(conn)
        try:
            await require_current_platform_admin(conn, actor_id)
        except HTTPException as exc:
            raise ResetRefused(403, "Only a platform admin can do this.") from exc

        row = await conn.fetchrow(
            "SELECT * FROM emergency_access_requests WHERE request_id = $1 FOR UPDATE", request_id)
        subject = _check_session(row, actor_id, session_token)

        # The same row lock every sign-in takes first, so none can slip in behind the reset.
        try:
            await lock_user_credential_issuance(conn, subject)
        except PrincipalUnavailable as exc:
            raise ResetRefused(409, "The colleague is no longer an active platform admin.") from exc
        person = await _staff(conn, subject)
        if person is None:
            raise ResetRefused(409, "The colleague is no longer an active platform admin.")

        # What "turn off the second step" does (mfa/status.py), for every device.
        await conn.execute(
            "UPDATE user_mfa SET enabled = FALSE, verified_at = NULL, updated_at = NOW(), "
            "last_used_at = NULL WHERE user_id = $1", subject)
        await conn.execute("UPDATE user_profiles SET mfa_enabled = FALSE WHERE id = $1", subject)
        codes = await invalidate_all_codes(conn, str(subject))
        sessions = await revoke_all_user_sessions(conn, str(subject), reason="mfa_disabled")
        refresh = await revoke_all_user_refresh_tokens(conn, str(subject), reason="mfa_disabled")
        # A half-finished sign-in must not complete afterwards (as a suspension does).
        await conn.execute(
            "UPDATE mfa_challenges SET used=TRUE,used_at=clock_timestamp() WHERE user_id=$1 AND used=FALSE",
            subject)

        done = {"subject_user_id": str(subject), "sessions_signed_out": sessions,
                "refresh_tokens_revoked": refresh, "recovery_codes_deleted": codes}
        now = datetime.now(timezone.utc)
        await conn.execute(
            "UPDATE emergency_access_requests SET session_terminated_at = $1, "
            "actions_taken = actions_taken || $2::jsonb WHERE request_id = $3",
            now, [{"action": SECOND_STEP_RESET, "by": str(actor_id), "at": now.isoformat(), **done}], request_id)
        await audit.log_in_transaction(
            conn, event_type=AuditEvent.EMERGENCY_ACCESS_USED, action="second_step_reset",
            actor_id=actor_id, actor_role="platform_admin", tenant_id=person["tenant_id"],
            resource_type="user", resource_id=subject,
            metadata={"emergency_request_id": str(request_id), **done},
        )
    return {"reset": True, "subject_user_id": str(subject), "sessions_signed_out": sessions}


async def setup_is_open(conn, user_id) -> bool:
    """True for a day after two staff members reset this person's second step.

    With the mandatory staff rule on, this is the only way to set up a first one.
    It serves a new colleague too: their reset has nothing to switch off.
    """
    return bool(await conn.fetchval(
        "SELECT EXISTS(SELECT 1 FROM emergency_access_requests WHERE scenario = $1 "
        "AND requested_access = ARRAY[$2::text]::text[] "
        "AND EXISTS(SELECT 1 FROM jsonb_array_elements(actions_taken) done WHERE done->>'action' = $3) "
        "AND session_terminated_at > NOW() - make_interval(hours => $4))",
        EmergencyScenario.PLATFORM_ADMIN_LOCKOUT.value, f"{SECOND_STEP_RESET}:{UUID(str(user_id))}",
        SECOND_STEP_RESET, SETUP_OPEN_HOURS,
    ))


def _check_session(row, actor_id: str, session_token: str) -> UUID:
    """The colleague to reset, if this person may use this session now."""
    if row is None:
        raise ResetRefused(404, "Request not found")
    if str(row["requestor_id"]) != str(actor_id):
        raise ResetRefused(403, "Only the person who asked can use this session.")
    subject = reset_subject(row["scenario"], row["requested_access"])
    if subject is None:
        raise ResetRefused(409, "This request is a written record. It does not open anything.")
    if row["status"] != EmergencyStatus.USED.value or not row["session_token_hash"]:
        raise ResetRefused(409, "No session has been started for this request.")
    offered = hashlib.sha256(session_token.encode()).hexdigest()
    if not hmac.compare_digest(offered, row["session_token_hash"]):
        raise ResetRefused(403, "This session token does not belong to this request.")
    if row["session_terminated_at"] is not None or row["expires_at"] <= datetime.now(timezone.utc):
        raise ResetRefused(409, "This session has already been used, ended or expired.")

    raw = row["approvals"]
    approvals = raw if isinstance(raw, list) else (json.loads(raw) if raw else [])
    approvers = EmergencyAccess._verified_approver_ids(approvals, row["requestor_id"])
    if str(subject) == str(actor_id) or str(subject) in approvers or len(approvers) < row["approvers_required"]:
        raise ResetRefused(409, "This request does not have the approvals it needs. Make a new one.")
    return subject
