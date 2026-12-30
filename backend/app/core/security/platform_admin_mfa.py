"""Default-off platform-admin MFA policy over already-verified DB evidence.

Enrollment and token/client claims are not a completed second factor. Callers
must first establish the current principal and an active session for that user.
This module neither authenticates service tokens nor creates/mutates sessions.
"""
from fastapi import Request

from app.core.config import get_settings
from app.core.security.rbac import UserRole, normalize_role


MFA_REQUIRED_CODE = "platform_admin_mfa_required"


def policy_enabled() -> bool:
    return getattr(get_settings(), "platform_admin_mfa_required", False) is True


def requires_verified_mfa(principal, session, *, enabled: bool) -> bool:
    """Pure decision: only strict server-recorded MFA for this user satisfies it."""
    if not enabled or normalize_role(principal.get("role") or "user") != UserRole.PLATFORM_ADMIN:
        return False
    return (
        not session
        or session.get("mfa_verified") is not True
        or str(session.get("user_id")) != str(principal.get("id"))
    )


def allow_without_second_step(scope: str):
    """Mark a route that staff may use while the policy still refuses their session.

    "setup": turning on a first second step, after two other staff opened it.
    "sign_out": ending the own session. Without these two, a new colleague, or one
    whose second step was reset, could never get in once the policy is on. Only the
    route's own definition carries the mark; nothing in a request can set it.
    """
    async def mark(request: Request) -> None:
        request.state.second_step_exemption = scope

    return mark


async def is_exempt(conn, request, user_id) -> bool:
    scope = getattr(request.state, "second_step_exemption", None)
    if scope != "setup":
        return scope == "sign_out"
    # Someone who has a second step must use it, here too. Without one, the password
    # alone is not enough: anyone who knows it could add their own authenticator.
    if await conn.fetchval("SELECT enabled FROM user_mfa WHERE user_id = $1", str(user_id)):
        return False
    from app.core.security.second_step_reset import setup_is_open

    return await setup_is_open(conn, user_id)


def denial_detail() -> dict:
    return {
        "code": MFA_REQUIRED_CODE,
        "message": "Platform administrators must sign in again and complete two-factor verification.",
    }
