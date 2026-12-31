"""
Emergency Access Module - Break-glass dual-control access
"""
import hashlib
import json
import secrets
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from enum import Enum
from typing import Any, Optional
from uuid import UUID, uuid4

import redis.asyncio as aioredis
import asyncpg
from pydantic import BaseModel

from app.core.db_utils import acquire_with_tenant
from app.core.security.lockout import check_account_locked, record_login_attempt
from app.core.security.totp import decrypt_totp_secret, verify_totp_step

TOTP_VERIFICATION = "totp_step_up"
# login_attempts.ip_address is NOT NULL; the approval has no client address here.
APPROVAL_ATTEMPT_SOURCE = "emergency-access"


# The only access an approved session can open. Anything else typed into a
# request is a written record and opens nothing.
SECOND_STEP_RESET = "second_step_reset"
OPENABLE_ACCESS = {SECOND_STEP_RESET: "Reset a colleague's second sign-in step"}


def reset_subject(scenario: str, requested_access: list[str]) -> Optional[UUID]:
    """Whose second step this request resets, or None. The one place that reads
    the stored "second_step_reset:<user id>" form."""
    if scenario != "platform_admin_lockout" or len(requested_access) != 1:
        return None
    name, _, subject = requested_access[0].partition(":")
    if name != SECOND_STEP_RESET:
        return None
    try:
        return UUID(subject)
    except ValueError:
        return None


def public_access(scenario: str, requested_access: list[str]) -> list[str]:
    """The requested access as people and callers see it, without the stored user id."""
    return [SECOND_STEP_RESET] if reset_subject(scenario, requested_access) else requested_access


class EmergencyScenario(str, Enum):
    """Emergency access scenarios"""
    SECURITY_INCIDENT = "security_incident"
    PLATFORM_ADMIN_LOCKOUT = "platform_admin_lockout"
    COMPLIANCE_INVESTIGATION = "compliance_investigation"
    DISASTER_RECOVERY = "disaster_recovery"


class EmergencyStatus(str, Enum):
    """Emergency request status"""
    PENDING = "pending"
    APPROVED = "approved"
    DENIED = "denied"
    EXPIRED = "expired"
    USED = "used"
    CANCELLED = "cancelled"


class ApprovalInfo(BaseModel):
    """Approval information"""
    approver_id: UUID
    approved_at: datetime
    method: str  # only "totp" is implemented
    verification: Optional[str] = None


class EmergencyAccessRequest(BaseModel):
    """Emergency access request model"""
    request_id: UUID
    created_at: datetime
    requestor_id: UUID
    scenario: EmergencyScenario
    justification: str
    requested_access: list[str]
    approvers_required: int
    approvals: list[ApprovalInfo]
    status: EmergencyStatus
    approved_at: Optional[datetime]
    expires_at: datetime
    session_created_at: Optional[datetime]
    session_terminated_at: Optional[datetime]
    session_token_hash: Optional[str]
    actions_taken: list[dict]
    reviewed_at: Optional[datetime]
    reviewed_by: Optional[UUID]
    review_notes: Optional[str]


class EmergencySession(BaseModel):
    """Emergency session"""
    session_token: str
    request_id: UUID
    requestor_id: UUID
    created_at: datetime
    expires_at: datetime
    permissions: list[str]


class EmergencyAccess:
    """
    Break-glass emergency access with dual-control approval.

    Features:
    - Dual-control approval (requires 2+ approvers)
    - Time-limited sessions
    - Full audit trail of all actions
    - Post-incident review workflow
    """

    # Required approvers by scenario
    APPROVER_REQUIREMENTS = {
        EmergencyScenario.SECURITY_INCIDENT: 2,
        EmergencyScenario.PLATFORM_ADMIN_LOCKOUT: 2,
        EmergencyScenario.COMPLIANCE_INVESTIGATION: 1,
        EmergencyScenario.DISASTER_RECOVERY: 2,
    }

    # Session TTL by scenario (hours)
    SESSION_TTL = {
        EmergencyScenario.SECURITY_INCIDENT: 4,
        EmergencyScenario.PLATFORM_ADMIN_LOCKOUT: 4,
        EmergencyScenario.COMPLIANCE_INVESTIGATION: 24,
        EmergencyScenario.DISASTER_RECOVERY: 72,
    }

    def __init__(
        self,
        db_pool: asyncpg.Pool,
        redis_client: Optional[aioredis.Redis] = None,
    ):
        self.db_pool = db_pool
        self.redis = redis_client

    async def request(
        self,
        requestor_id: UUID | str,
        scenario: EmergencyScenario,
        justification: str,
        required_access: list[str],
        subject_user_id: Optional[UUID] = None,
    ) -> EmergencyAccessRequest:
        """
        Request emergency break-glass access.

        Args:
            requestor_id: User requesting access
            scenario: Type of emergency
            justification: Detailed justification
            required_access: List of required permissions

        Returns:
            EmergencyAccessRequest
        """
        requestor_uuid = UUID(requestor_id) if isinstance(requestor_id, str) else requestor_id
        request_id = uuid4()

        approvers_required = self.APPROVER_REQUIREMENTS.get(scenario, 2)
        if scenario == EmergencyScenario.PLATFORM_ADMIN_LOCKOUT or subject_user_id is not None:
            # Imported here: that module builds on this one.
            from app.core.security.second_step_reset import plan_reset_request

            required_access, approvers_required = await plan_reset_request(
                self.db_pool, scenario.value, requestor_uuid, required_access, subject_user_id)

        # Calculate expiration (approvals must happen within 1 hour)
        expires_at = datetime.now(timezone.utc) + timedelta(hours=1)

        request = EmergencyAccessRequest(
            request_id=request_id,
            created_at=datetime.now(timezone.utc),
            requestor_id=requestor_uuid,
            scenario=scenario,
            justification=justification,
            requested_access=required_access,
            approvers_required=approvers_required,
            approvals=[],
            status=EmergencyStatus.PENDING,
            approved_at=None,
            expires_at=expires_at,
            session_created_at=None,
            session_terminated_at=None,
            session_token_hash=None,
            actions_taken=[],
            reviewed_at=None,
            reviewed_by=None,
            review_notes=None,
        )

        async with self.db_pool.acquire() as conn:
            await conn.execute(
                """
                INSERT INTO emergency_access_requests (
                    request_id, created_at, requestor_id, scenario, justification,
                    requested_access, approvers_required, approvals, status,
                    expires_at, actions_taken
                ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11)
                """,
                request_id, request.created_at, requestor_uuid, scenario.value,
                justification, required_access, approvers_required,
                # Pass raw Python objects, not pre-dumped JSON strings — the
                # pool's jsonb codec (app.core.db) already encodes via
                # json.dumps on write. Passing an already-serialized string
                # here would get double-encoded into a JSON string scalar.
                [], EmergencyStatus.PENDING.value, expires_at,
                []
            )

        # Notify potential approvers via Redis
        if self.redis:
            await self.redis.publish(
                "emergency:requests",
                json.dumps({
                    "type": "request_created",
                    "request_id": str(request_id),
                    "requestor_id": str(requestor_uuid),
                    "scenario": scenario.value,
                    "urgency": "high" if scenario == EmergencyScenario.SECURITY_INCIDENT else "medium"
                })
            )

        return request

    async def approve(
        self,
        request_id: UUID | str,
        approver_id: UUID | str,
        method: str = "totp",  # only "totp" is implemented
        verification_code: Optional[str] = None,
        approver_email: Optional[str] = None,
    ) -> dict:
        """
        Approve an emergency access request.

        The approver must prove possession of their enabled TOTP authenticator
        (same verifier and replay high-water mark as the sign-in step-up). The
        code is verified, never stored; the approval records only a marker.

        Args:
            request_id: Request being approved
            approver_id: Admin providing approval
            method: Verification method; only "totp" is implemented
            verification_code: Current TOTP code of the approver
            approver_email: The authenticated approver's e-mail: the key of
                sign-in's account lockout (login_attempts)

        Returns:
            Approval result with current status
        """
        request_uuid = UUID(request_id) if isinstance(request_id, str) else request_id
        approver_uuid = UUID(approver_id) if isinstance(approver_id, str) else approver_id

        if method != "totp":
            raise ValueError("Only TOTP approval is supported")
        if not verification_code or not verification_code.strip():
            raise ValueError("A current TOTP code is required")
        if not approver_email:
            raise ValueError("Approver e-mail is required")

        expired = False
        pending: dict = {}  # a refusal to record once the transaction has ended
        async with self.db_pool.acquire() as conn:
            async with self._refusal_recorded(conn, pending), conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM emergency_access_requests WHERE request_id = $1 FOR UPDATE",
                    request_uuid
                )

                if not row:
                    raise ValueError("Request not found")

                if row["status"] == EmergencyStatus.APPROVED.value:
                    # Already fully approved: a late approval must not re-time it.
                    raise ValueError("Request is already approved")
                if row["status"] != EmergencyStatus.PENDING.value:
                    raise ValueError(f"Request cannot be approved (status: {row['status']})")

                if row["expires_at"] < datetime.now(timezone.utc):
                    await conn.execute(
                        "UPDATE emergency_access_requests SET status = $1 WHERE request_id = $2",
                        EmergencyStatus.EXPIRED.value, request_uuid
                    )
                    expired = True
                else:
                    # Check if approver is the requestor (can't approve own request)
                    if row["requestor_id"] == approver_uuid:
                        raise ValueError("Cannot approve your own emergency request")
                    if approver_uuid == reset_subject(row["scenario"], row["requested_access"]):
                        raise ValueError("Cannot approve the reset of your own second sign-in step")

                    # Load existing approvals. The pool's jsonb codec (app.core.db)
                    # already decodes this to a list; guard covers pools/paths
                    # that still hand back a raw JSON string.
                    raw_approvals = row["approvals"]
                    approvals = raw_approvals if isinstance(raw_approvals, list) else (
                        json.loads(raw_approvals) if raw_approvals else []
                    )
                    # Legacy rows kept the typed code in plain text and never
                    # verified it: drop the code and never count them as proof.
                    approvals = [{k: v for k, v in a.items() if k != "verification_code"}
                                 for a in approvals]

                    # Check if already approved by this person
                    if any(a["approver_id"] == str(approver_uuid)
                           and a.get("verification") == TOTP_VERIFICATION for a in approvals):
                        raise ValueError("You have already approved this request")

                    mfa = await conn.fetchrow(
                        "SELECT totp_secret_enc, enabled, last_used_at FROM user_mfa "
                        "WHERE user_id = $1 FOR UPDATE",
                        str(approver_uuid),
                    )
                    if not mfa or not mfa["enabled"]:
                        raise ValueError("Enabled TOTP MFA is required for emergency approval")
                    # Same account lockout as sign-in (keyed by e-mail, counted
                    # from login_attempts) is checked before any code is tried.
                    email = approver_email
                    if await check_account_locked(conn, email) is not None:
                        pending.update(email=email, user_id=str(approver_uuid), reason="account_locked")
                        raise ValueError("Account is temporarily locked; try again later")
                    matched_step = verify_totp_step(
                        decrypt_totp_secret(mfa["totp_secret_enc"]),
                        verification_code,
                        last_used_at=mfa["last_used_at"],
                    )
                    if matched_step is None:
                        pending.update(email=email, user_id=str(approver_uuid),
                                       reason="emergency_approval_mfa_failed")
                        raise ValueError("Invalid or already used TOTP code")

                    await conn.execute(
                        "UPDATE user_mfa SET last_used_at = $2 WHERE user_id = $1",
                        str(approver_uuid), matched_step,
                    )

                    # Add approval (marker only, never the code)
                    approvals.append({
                        "approver_id": str(approver_uuid),
                        "approved_at": datetime.now(timezone.utc).isoformat(),
                        "method": method,
                        "verification": TOTP_VERIFICATION,
                    })

                    # Check if fully approved (verified approvals only)
                    approvers_required = row["approvers_required"]
                    verified_count = len(self._verified_approver_ids(approvals, row["requestor_id"]))
                    is_fully_approved = verified_count >= approvers_required

                    if is_fully_approved:
                        # Calculate session expiration
                        scenario = EmergencyScenario(row["scenario"])
                        session_ttl_hours = self.SESSION_TTL.get(scenario, 4)
                        new_expires_at = datetime.now(timezone.utc) + timedelta(hours=session_ttl_hours)

                        await conn.execute(
                            """
                            UPDATE emergency_access_requests
                            SET approvals = $1, status = $2, approved_at = $3, expires_at = $4
                            WHERE request_id = $5
                            """,
                            approvals, EmergencyStatus.APPROVED.value,
                            datetime.now(timezone.utc), new_expires_at, request_uuid
                        )
                    else:
                        await conn.execute(
                            "UPDATE emergency_access_requests SET approvals = $1 WHERE request_id = $2",
                            approvals, request_uuid
                        )
        if expired:
            raise ValueError("Request has expired")

        # Notify requestor if fully approved
        if is_fully_approved and self.redis:
            await self.redis.publish(
                f"emergency:user:{row['requestor_id']}",
                json.dumps({
                    "type": "request_approved",
                    "request_id": str(request_uuid),
                    "approvals_received": verified_count,
                    "session_ready": True
                })
            )

        return {
            "request_id": request_uuid,
            "approved": True,
            "fully_approved": is_fully_approved,
            "approvals_received": verified_count,
            "approvals_required": approvers_required,
        }

    @asynccontextmanager
    async def _refusal_recorded(self, conn, pending: dict):
        """Enter OUTSIDE ``conn.transaction()``. When the approval raises, the
        transaction has already rolled back and released its row locks by the
        time this runs; the refusal in ``pending`` (reason, user_id, email) is
        then recorded in login_attempts on the SAME connection, as sign-in does
        for a failed MFA step. Never a second connection, never under a lock."""
        try:
            yield
        except ValueError:
            if pending:
                await record_login_attempt(
                    conn, email=pending["email"], user_id=pending["user_id"],
                    ip_address=APPROVAL_ATTEMPT_SOURCE, success=False,
                    failure_reason=pending["reason"],
                )
            raise

    @staticmethod
    def _verified_approver_ids(approvals: list, requestor_id) -> set:
        """Distinct non-requestor approvers whose approval carries the TOTP marker."""
        return {
            str(a["approver_id"]) for a in approvals
            if a.get("verification") == TOTP_VERIFICATION and a.get("method") == "totp"
            and str(a["approver_id"]) != str(requestor_id)
        }

    async def deny(
        self,
        request_id: UUID | str,
        denied_by: UUID | str,
        reason: str,
    ) -> dict:
        """Deny a request that waits or has not been used yet. A used one keeps its record."""
        request_uuid = UUID(request_id) if isinstance(request_id, str) else request_id
        denier_uuid = UUID(denied_by) if isinstance(denied_by, str) else denied_by

        async with self.db_pool.acquire() as conn:
            changed = await conn.execute(
                """
                UPDATE emergency_access_requests
                SET status = $1, reviewed_by = $2, reviewed_at = $3, review_notes = $4
                WHERE request_id = $5 AND status = ANY($6::text[])
                """,
                EmergencyStatus.DENIED.value, denier_uuid, datetime.now(timezone.utc),
                reason, request_uuid, [EmergencyStatus.PENDING.value, EmergencyStatus.APPROVED.value]
            )

        return {"request_id": request_uuid, "denied": changed != "UPDATE 0"}

    async def create_session(
        self,
        request_id: UUID | str,
    ) -> EmergencySession:
        """
        Create an emergency access session after approval.

        Args:
            request_id: Approved request

        Returns:
            EmergencySession with token
        """
        request_uuid = UUID(request_id) if isinstance(request_id, str) else request_id

        async with self.db_pool.acquire() as conn:
            async with conn.transaction():
                row = await conn.fetchrow(
                    "SELECT * FROM emergency_access_requests WHERE request_id = $1 FOR UPDATE",
                    request_uuid
                )

                if not row:
                    raise ValueError("Request not found")

                if row["status"] != EmergencyStatus.APPROVED.value:
                    raise ValueError("Request not approved")

                if row["expires_at"] < datetime.now(timezone.utc):
                    raise ValueError("Approval has expired")

                if row["session_created_at"]:
                    raise ValueError("Session already created")

                raw = row["approvals"]
                approvals = raw if isinstance(raw, list) else (json.loads(raw) if raw else [])
                if len(self._verified_approver_ids(approvals, row["requestor_id"])) < row["approvers_required"]:
                    raise ValueError("Verified approvals are required; create a new request")

                # Generate session token
                session_token = secrets.token_urlsafe(64)
                token_hash = hashlib.sha256(session_token.encode()).hexdigest()

                # Update request
                await conn.execute(
                    """
                    UPDATE emergency_access_requests
                    SET session_created_at = $1, session_token_hash = $2, status = $3
                    WHERE request_id = $4
                    """,
                    datetime.now(timezone.utc), token_hash, EmergencyStatus.USED.value,
                    request_uuid
                )

        # Publish emergency access used alert
        if self.redis:
            await self.redis.publish(
                "security:alerts",
                json.dumps({
                    "type": "emergency_access_used",
                    "request_id": str(request_uuid),
                    "requestor_id": str(row["requestor_id"]),
                    "scenario": row["scenario"],
                    "severity": "critical"
                })
            )

        return EmergencySession(
            session_token=session_token,
            request_id=request_uuid,
            requestor_id=row["requestor_id"],
            created_at=datetime.now(timezone.utc),
            expires_at=row["expires_at"],
            permissions=row["requested_access"],
        )

    async def validate_session(
        self,
        session_token: str,
    ) -> Optional[EmergencySession]:
        """Validate an emergency session token"""
        token_hash = hashlib.sha256(session_token.encode()).hexdigest()

        async with self.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                """
                SELECT * FROM emergency_access_requests
                WHERE session_token_hash = $1
                AND status = $2
                AND expires_at > NOW()
                AND session_terminated_at IS NULL
                """,
                token_hash, EmergencyStatus.USED.value
            )

        if not row:
            return None

        return EmergencySession(
            session_token=session_token,
            request_id=row["request_id"],
            requestor_id=row["requestor_id"],
            created_at=row["session_created_at"],
            expires_at=row["expires_at"],
            permissions=row["requested_access"],
        )

    async def terminate_session(
        self,
        request_id: UUID | str,
        terminated_by: Optional[UUID | str] = None,
        reason: str = "Session completed",
    ) -> bool:
        """End a started session early. False when there is no running session to end."""
        request_uuid = UUID(request_id) if isinstance(request_id, str) else request_id
        terminator_uuid = UUID(terminated_by) if isinstance(terminated_by, str) else terminated_by

        async with self.db_pool.acquire() as conn:
            changed = await conn.execute(
                """
                UPDATE emergency_access_requests
                SET session_terminated_at = $1, actions_taken = actions_taken || $2::jsonb
                WHERE request_id = $3
                  AND session_created_at IS NOT NULL AND session_terminated_at IS NULL
                """,
                datetime.now(timezone.utc),
                [{
                    "action": "terminated",
                    "by": str(terminator_uuid) if terminator_uuid else "system",
                    "at": datetime.now(timezone.utc).isoformat(),
                    "reason": reason
                }],
                request_uuid
            )

        return changed != "UPDATE 0"

    async def log_action(
        self,
        request_id: UUID | str,
        action: str,
        details: dict,
    ) -> bool:
        """Log an action taken during emergency session"""
        request_uuid = UUID(request_id) if isinstance(request_id, str) else request_id

        action_entry = {
            "action": action,
            "details": details,
            "at": datetime.now(timezone.utc).isoformat(),
        }

        async with self.db_pool.acquire() as conn:
            await conn.execute(
                """
                UPDATE emergency_access_requests
                SET actions_taken = actions_taken || $1::jsonb
                WHERE request_id = $2
                """,
                [action_entry], request_uuid
            )

        return True

    async def complete_review(
        self,
        request_id: UUID | str,
        reviewed_by: UUID | str,
        notes: str,
    ) -> bool:
        """Save the post-incident review. False when the request is still waiting."""
        request_uuid = UUID(request_id) if isinstance(request_id, str) else request_id
        reviewer_uuid = UUID(reviewed_by) if isinstance(reviewed_by, str) else reviewed_by

        async with self.db_pool.acquire() as conn:
            changed = await conn.execute(
                """
                UPDATE emergency_access_requests
                SET reviewed_at = $1, reviewed_by = $2, review_notes = $3
                WHERE request_id = $4 AND status <> 'pending'
                """,
                datetime.now(timezone.utc), reviewer_uuid, notes, request_uuid
            )

        return changed != "UPDATE 0"

    async def get_pending_requests(
        self,
    ) -> list[EmergencyAccessRequest]:
        """Get all pending emergency access requests"""
        async with self.db_pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM emergency_access_requests
                WHERE status = $1 AND expires_at > NOW()
                ORDER BY created_at DESC
                """,
                EmergencyStatus.PENDING.value
            )

        return [self._row_to_model(row) for row in rows]

    async def get_requests(self, status: Optional[str] = None) -> list[EmergencyAccessRequest]:
        """The newest 200 requests, all or with one stored status."""
        # None: these requests are made by platform staff and belong to no workspace.
        async with acquire_with_tenant(self.db_pool, None) as conn:
            rows = await conn.fetch(
                """
                SELECT * FROM emergency_access_requests
                WHERE $1::text IS NULL OR status = $1
                ORDER BY created_at DESC LIMIT 200
                """,
                status
            )

        return [self._row_to_model(row) for row in rows]

    async def get_request(
        self,
        request_id: UUID | str,
    ) -> Optional[EmergencyAccessRequest]:
        """Get a specific emergency access request"""
        request_uuid = UUID(request_id) if isinstance(request_id, str) else request_id

        async with self.db_pool.acquire() as conn:
            row = await conn.fetchrow(
                "SELECT * FROM emergency_access_requests WHERE request_id = $1",
                request_uuid
            )

        return self._row_to_model(row) if row else None

    def _row_to_model(self, row: asyncpg.Record) -> EmergencyAccessRequest:
        """Convert database row to EmergencyAccessRequest"""
        raw_approvals = row["approvals"]
        approvals_data = raw_approvals if isinstance(raw_approvals, list) else (
            json.loads(raw_approvals) if raw_approvals else []
        )
        approvals = [
            ApprovalInfo(
                approver_id=a["approver_id"],
                approved_at=a["approved_at"],
                method=a["method"],
                verification=a.get("verification")
            )
            for a in approvals_data
        ]

        return EmergencyAccessRequest(
            request_id=row["request_id"],
            created_at=row["created_at"],
            requestor_id=row["requestor_id"],
            scenario=EmergencyScenario(row["scenario"]),
            justification=row["justification"],
            requested_access=row["requested_access"],
            approvers_required=row["approvers_required"],
            approvals=approvals,
            status=EmergencyStatus(row["status"]),
            approved_at=row["approved_at"],
            expires_at=row["expires_at"],
            session_created_at=row["session_created_at"],
            session_terminated_at=row["session_terminated_at"],
            session_token_hash=row["session_token_hash"],
            actions_taken=(
                row["actions_taken"] if isinstance(row["actions_taken"], list)
                else (json.loads(row["actions_taken"]) if row["actions_taken"] else [])
            ),
            reviewed_at=row["reviewed_at"],
            reviewed_by=row["reviewed_by"],
            review_notes=row["review_notes"],
        )


# Convenience function for dependency injection
async def get_emergency_access(
    db_pool: asyncpg.Pool,
    redis_client: Optional[aioredis.Redis] = None
) -> EmergencyAccess:
    """Factory function for creating emergency access service"""
    return EmergencyAccess(db_pool, redis_client)
