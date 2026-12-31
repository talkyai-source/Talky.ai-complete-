"""
Shared API Dependencies

Provides dependency injection for:
- Database connection (get_db) — via asyncpg pool from ServiceContainer
- Current authenticated user (get_current_user) — via JWT
- Admin authorization (require_admin)
- RBAC authorization (require_role, require_permission)
- Tenant isolation (require_tenant_access, require_tenant_member)
- Optional user (get_optional_user)

Uses local JWT verification.

Day 4 RBAC Additions:
- Role-based access control with hierarchy
- Permission-based access control
- Tenant membership validation
- Cross-tenant access logging
"""
import hashlib
import logging
import os
from typing import Literal, Optional, Set
from dataclasses import dataclass, field

from fastapi import Cookie, Depends, HTTPException, Header, status, Request
import asyncpg

from app.core.container import get_db_pool_from_container
from app.core.db_utils import acquire_with_tenant
from app.core.jwt_security import JWTValidationError, decode_and_validate_token
from app.core.security.device_fingerprint import generate_device_fingerprint
from app.core.security.sessions import (
    SESSION_COOKIE_NAME,
    get_session_by_id,
    validate_session,
)

logger = logging.getLogger(__name__)


@dataclass
class CurrentUser:
    """User context extracted from JWT token"""
    id: str
    email: str
    tenant_id: Optional[str] = None
    role: str = "user"
    name: Optional[str] = None
    business_name: Optional[str] = None
    minutes_remaining: Optional[int] = None
    minutes_state: Literal["known", "unlimited", "unavailable"] = "unavailable"

    # Day 4: RBAC cache
    _permissions: Optional[Set[str]] = field(default=None, repr=False)

    def has_permission(self, permission: str) -> bool:
        """Check if user has a specific permission (uses cached permissions if available)."""
        if self._permissions is not None:
            return permission in self._permissions
        # Fallback to role-based check
        from app.core.security.rbac import UserRole, ROLE_DEFAULT_PERMISSIONS, normalize_role
        user_role = normalize_role(self.role)
        user_perms = ROLE_DEFAULT_PERMISSIONS.get(user_role, set())
        return permission in {p.value for p in user_perms}

    def set_permissions(self, permissions: Set[str]) -> None:
        """Cache user's effective permissions."""
        self._permissions = permissions

    def __getitem__(self, key: str):
        return getattr(self, key)

    def get(self, key: str, default=None):
        return getattr(self, key, default)


def get_db_pool() -> asyncpg.Pool:
    """
    FastAPI dependency — returns the asyncpg pool from the ServiceContainer.
    """
    return get_db_pool_from_container()


def get_db_read_pool() -> asyncpg.Pool:
    """
    Phase 3.3 — read-replica pool dependency. Falls back to the
    primary pool when no replica is configured (so dev/staging keeps
    working unchanged).
    """
    from app.core.db import get_read_pool
    try:
        return get_read_pool()
    except RuntimeError:
        # Pool isn't initialized in this context — fall back.
        return get_db_pool_from_container()


from app.core.postgres_adapter import Client
from app.api.v1.resource_client import ResourceClient


def _assert_db_env_configured() -> None:
    """Keep legacy direct calls explicit when DB env configuration is absent."""
    missing = [
        name
        for name in ("SUPABASE_URL", "SUPABASE_SERVICE_KEY")
        if not os.getenv(name)
    ]
    if missing:
        raise RuntimeError(f"Missing database configuration: {', '.join(missing)}")


# Backward-compat alias
def get_db_client(pool: asyncpg.Pool = Depends(get_db_pool)) -> Client:
    """
    Backward-compat alias -> returns Postgres adapter client wrapping asyncpg pool.
    Shim allows legacy code using .table() to work.
    """
    # When called outside FastAPI dependency injection, `pool` can be a
    # Depends marker instead of an asyncpg pool. Resolve from container.
    if not hasattr(pool, "acquire"):
        try:
            pool = get_db_pool()
        except RuntimeError:
            _assert_db_env_configured()
            raise
    return ResourceClient(pool)


def get_db_read_client(pool: asyncpg.Pool = Depends(get_db_read_pool)) -> Client:
    """Phase 3.3 — Client wrapping the read-replica pool.

    Use as a FastAPI dependency on read-only endpoints (campaign list,
    contact search, transcripts list, etc.) so the primary's connection
    budget stays available for writes / transactions:

        @router.get("/")
        async def list_campaigns(
            db_client: Client = Depends(get_db_read_client),
            ...
        ):

    When no read replica is configured (`READ_DATABASE_URL` unset),
    this aliases the primary so existing single-DB deploys keep working.
    """
    if not hasattr(pool, "acquire"):
        try:
            pool = get_db_read_pool()
        except RuntimeError:
            _assert_db_env_configured()
            raise
    return Client(pool)


def _get_client_ip(request: Request) -> str:
    from app.core.api_security_middleware import resolve_client_ip

    return resolve_client_ip(request)


async def _resolve_cookie_session(
    request: Request,
    raw_session_token: str,
    db_client: Client,
) -> Optional[dict]:
    session_id = getattr(request.state, "session_id", None)
    session_user_id = getattr(request.state, "session_user_id", None)
    if session_id and session_user_id:
        return {
            "id": str(session_id),
            "user_id": str(session_user_id),
        }

    fingerprint = generate_device_fingerprint(request)
    # Session validation runs before a tenant can be trusted; token/fingerprint
    # predicates provide the lookup boundary until the profile supplies tenant_id.
    async with acquire_with_tenant(db_client.pool, None) as conn:
        return await validate_session(
            conn,
            raw_session_token,
            current_ip=_get_client_ip(request),
            current_fingerprint=fingerprint,
        )


def _clear_current_user_scope(request: Request) -> None:
    """Discard claim-derived authority before resolving the current account."""
    from app.core.security.tenant_isolation import clear_tenant_context

    clear_tenant_context()
    for name in (
        "tenant_id", "user_id", "user_role", "authenticated_session_id",
        "authenticated_user_id", "target_tenant_id", "session_mfa_verified",
    ):
        setattr(request.state, name, None)
    request.state.cross_tenant_access = False


def _publish_current_user_scope(
    request: Request, user: CurrentUser, session_id: str,
) -> None:
    """Give every supported credential transport the same verified DB scope."""
    try:
        from app.core.security.tenant_isolation import (
            set_bypass_rls, set_current_tenant_id, set_current_user_context,
        )

        bypass = normalize_role(user.role) == UserRole.PLATFORM_ADMIN
        # Explicitly replace both values: a demotion must remove bypass, and a
        # principal without a tenant must not inherit a previous tenant claim.
        set_current_tenant_id(user.tenant_id)
        set_bypass_rls(bypass)
        set_current_user_context(user)
        request.state.tenant_id = user.tenant_id
        request.state.user_id = user.id
        request.state.user_role = user.role
        target_tenant = request.headers.get("X-Tenant-ID")
        if bypass and target_tenant and target_tenant != user.tenant_id:
            # Observation only. Target-specific dependencies still validate
            # access; this header never selects the database tenant here.
            request.state.cross_tenant_access = True
            request.state.target_tenant_id = target_tenant
        request.state.authenticated_session_id = session_id
        request.state.authenticated_user_id = user.id
    except Exception as exc:
        _clear_current_user_scope(request)
        logger.error("Current account scope failed type=%s", type(exc).__name__)
        raise HTTPException(
            status_code=503, detail="Account verification is temporarily unavailable",
        ) from exc


async def get_current_user(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
    access_cookie: Optional[str] = Cookie(None, alias="talky_at"),
) -> CurrentUser:
    """
    Resolve a current session-bound account from access JWT or legacy session.

    A supplied Bearer and access cookie must agree on user, session and tenant;
    neither silently overrides a conflicting identity. Legacy session cookies
    must agree too. All paths recheck the active, verified profile and current
    membership; optional expected-identity headers only detect inconsistency.

    JWT is signed with JWT_SECRET (HS256).
    """
    _clear_current_user_scope(request)
    from app.core.security.principal import (
        PrincipalUnavailable, assert_expected_identity, load_current_principal,
    )

    payload = None
    session = None
    if authorization or access_cookie:
        token = access_cookie
        if authorization:
            parts = authorization.split()
            if len(parts) != 2 or parts[0].lower() != "bearer":
                raise HTTPException(status_code=401, detail="Invalid authorization format")
            token = parts[1]
        try:
            payload = decode_and_validate_token(token)
            if authorization and access_cookie:
                cookie_payload = decode_and_validate_token(access_cookie)
                if any(cookie_payload.get(key) != payload.get(key) for key in ("sub", "sid", "tenant_id")):
                    raise HTTPException(status_code=409, detail={"code": "identity_changed",
                        "message": "Your signed-in account changed. Refresh this page before continuing."})
        except JWTValidationError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        user_id = payload.get("sub")
        session_id = payload.get("sid")
        if not user_id or not isinstance(session_id, str) or not session_id.strip():
            raise HTTPException(status_code=401, detail="Session-bound token required. Please sign in again.")
    elif not session_cookie:
        raise HTTPException(status_code=401, detail="Authorization required")

    # Reject absent/malformed credentials without needing a database. Once a
    # credential requires live verification, any unavailable storage is a 503,
    # never an authenticated fallback or an unhandled container exception.
    try:
        client = get_db_client()
        if payload is not None:
            async with acquire_with_tenant(client.pool, None) as conn:
                session = await get_session_by_id(conn, session_id, user_id=user_id)
            if not session:
                raise HTTPException(status_code=401, detail="Your login session has ended. Please sign in again.")
            if session_cookie:
                cookie_session = await _resolve_cookie_session(request, session_cookie, client)
                if (not cookie_session or str(cookie_session.get("id")) != str(session["id"])
                        or str(cookie_session.get("user_id")) != str(user_id)):
                    raise HTTPException(status_code=401, detail="Session mismatch. Please sign in again.")
        else:
            session = await _resolve_cookie_session(request, session_cookie, client)
            if not session:
                raise HTTPException(status_code=401, detail="Session has expired or is invalid")
            user_id = str(session["user_id"])
        async with acquire_with_tenant(client.pool, None) as conn:
            row = await load_current_principal(conn, user_id,
                tenant_id=payload.get("tenant_id") if payload else None)
        from app.core.security.platform_admin_mfa import (
            denial_detail, is_exempt, policy_enabled, requires_verified_mfa,
        )
        mfa_required = policy_enabled()
        if mfa_required and normalize_role(row["role"]) == UserRole.PLATFORM_ADMIN:
            if payload is None:
                # Legacy middleware/cookie validation does not carry factor
                # evidence. Reload this exact active user/session, never trust
                # an enrollment flag or a cached request-state MFA hint.
                async with acquire_with_tenant(client.pool, None) as conn:
                    session = await get_session_by_id(conn, str(session["id"]), user_id=user_id)
                if not session:
                    raise HTTPException(status_code=401, detail="Your login session has ended. Please sign in again.")
            if requires_verified_mfa(row, session, enabled=mfa_required):
                async with acquire_with_tenant(client.pool, None) as conn:
                    exempt = await is_exempt(conn, request, user_id)
                if not exempt:
                    raise HTTPException(status_code=403, detail=denial_detail())
    except HTTPException:
        raise
    except PrincipalUnavailable as exc:
        detail = ("Your tenant membership is no longer active. Contact your account administrator."
                  if exc.code in {"membership_required", "membership_role_unavailable"}
                  else "Your account or login context is no longer available. Please sign in again.")
        raise HTTPException(status_code=401, detail=detail) from exc
    except Exception as exc:
        logger.error("Current account lookup failed type=%s", type(exc).__name__)
        raise HTTPException(status_code=503, detail="Account verification is temporarily unavailable") from exc
    assert_expected_identity(request, row)

    from app.services.scripts.tenant_minutes import compute_tenant_minutes_status
    meter = await compute_tenant_minutes_status(
        client.pool,
        str(row["tenant_id"]) if row["tenant_id"] else None,
    )

    resolved_tenant_id = str(row["tenant_id"]) if row["tenant_id"] else None

    user = CurrentUser(
        id=str(row["id"]),
        email=row["email"] or "",
        tenant_id=resolved_tenant_id,
        role=row["role"] or "user",
        name=row["name"],
        business_name=row["business_name"],
        **meter.allowance(),
    )
    # The legal-acceptance gate decides BEFORE the user is published to the
    # request, so a refused request leaves no published user behind.
    from app.core.security.legal_gate import enforce_legal_acceptance
    await enforce_legal_acceptance(request, user, client.pool)
    _publish_current_user_scope(request, user, str(session["id"]))
    # This session's own server-recorded factor evidence, for /auth/me (G2).
    # Unknown (None), never False, when a legacy cookie session lacks the column.
    request.state.session_mfa_verified = (
        session["mfa_verified"] is True if "mfa_verified" in session else None
    )
    return user


async def get_optional_user(
    request: Request,
    authorization: Optional[str] = Header(None, alias="Authorization"),
    session_cookie: Optional[str] = Cookie(None, alias=SESSION_COOKIE_NAME),
    access_cookie: Optional[str] = Cookie(None, alias="talky_at"),
) -> Optional[CurrentUser]:
    """
    Get current user if authenticated, otherwise return None.
    Useful for endpoints that work both with and without auth.
    """
    if not authorization and not session_cookie and not access_cookie:
        _clear_current_user_scope(request)
        return None
    try:
        return await get_current_user(
            request=request,
            authorization=authorization,
            session_cookie=session_cookie,
            access_cookie=access_cookie,
        )
    except HTTPException:
        _clear_current_user_scope(request)
        return None


# =============================================================================
# Day 4: RBAC Dependencies
# =============================================================================

# Re-export RBAC dependencies for convenience
from app.core.security.rbac import (
    UserRole,
    Permission,
    require_role,
    require_permission,
    get_user_permissions,
    get_user_role_in_tenant,
    get_user_tenants,
    normalize_role,
)
# Tenant-isolation helpers are re-exported LAZILY (PEP 562 module __getattr__),
# not imported here.
#
# WHY: `app.core.security.tenant_isolation` imports `CurrentUser` and
# `get_current_user` from THIS module at its own import time, so the two form a
# cycle. An eager import here only worked when `dependencies` happened to be
# imported first — then tenant_isolation's import of it re-entered a module that
# had already defined both names. Import `tenant_isolation` first (as
# `call_service` -> `tenant_isolation` does, which is what any test module
# importing call_service before the app package triggers) and the cycle fails
# the other way round:
#
#     ImportError: cannot import name 'TenantContext' from partially
#     initialized module 'app.core.security.tenant_isolation'
#
# — because this line runs while tenant_isolation has only executed as far as
# its own import statement. Two test modules could not be collected standalone
# for exactly this reason; they passed only under a full-suite collection where
# conftest imported the app first, which made the ordering accidental rather
# than guaranteed.
#
# Nothing in this module needs these names at import time — they are used inside
# one function body (see `validate_tenant_access` below) and listed in
# `__all__` for callers that do `from app.api.v1.dependencies import
# TenantContext`. Resolving them on first attribute access keeps that public
# surface identical while removing the ordering dependency entirely.
_TENANT_ISOLATION_REEXPORTS = frozenset({
    "TenantContext",
    "require_tenant_access",
    "get_tenant_context_dependency",
    "get_current_tenant_id",
    "validate_tenant_access",
})


def __getattr__(name: str):  # PEP 562
    if name in _TENANT_ISOLATION_REEXPORTS:
        from app.core.security import tenant_isolation

        value = getattr(tenant_isolation, name)
        globals()[name] = value  # cache — subsequent lookups skip __getattr__
        return value
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


async def require_admin(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """
    Require admin role for endpoint access.

    Day 4: Updated to use new RBAC system.
    Accepts: tenant_admin, partner_admin, platform_admin
    """
    user_role = normalize_role(current_user.role)

    # Allow all admin levels
    allowed_roles = {UserRole.TENANT_ADMIN, UserRole.PARTNER_ADMIN, UserRole.PLATFORM_ADMIN}

    if user_role not in allowed_roles:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin access required",
        )
    return current_user


async def require_admin_tenant(
    current_user: CurrentUser = Depends(require_admin),
) -> CurrentUser:
    """Admin gate for TENANT-SCOPED admin routes.

    Role policy is identical to ``require_admin`` (tenant_admin and above) —
    this is deliberately NOT a privilege change, so customer-facing admin
    features keep working. What it adds is the guarantee that the caller
    carries a ``tenant_id``, which lets the route filter every query by
    ``current_user.tenant_id``.

    Why the guard matters: a principal whose profile has a NULL tenant_id
    would otherwise produce ``WHERE tenant_id = NULL`` (or, worse, an
    unfiltered query if a caller skipped the filter) — a fail-OPEN that
    reintroduces the cross-tenant read this dependency exists to close.
    Failing closed with 403 keeps the isolation invariant total.

    Use for routes over tenant-owned tables. Genuinely platform-wide tables
    must use ``require_platform_admin`` instead.
    """
    if not current_user.tenant_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant context required for this operation",
        )
    return current_user


async def require_platform_admin(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """Require platform_admin role (highest privilege level)."""
    user_role = normalize_role(current_user.role)

    if user_role != UserRole.PLATFORM_ADMIN:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Platform admin access required",
        )
    return current_user


async def require_tenant_member(
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """
    Require that the user is a member of the tenant they're accessing.

    Extracts tenant_id from header (X-Tenant-ID), path, or falls back to user's default tenant.
    Platform admins bypass this check.
    """
    # Extract tenant_id from various sources
    tenant_id = (
        request.headers.get("X-Tenant-ID")
        or request.path_params.get("tenant_id")
        or current_user.tenant_id
    )

    if not tenant_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Tenant ID required",
        )

    # Platform admins can access all tenants
    user_role = normalize_role(current_user.role)
    if user_role == UserRole.PLATFORM_ADMIN:
        # Set context for the rest of the request
        from app.core.security.tenant_isolation import set_current_tenant_id, set_bypass_rls
        set_current_tenant_id(tenant_id)
        set_bypass_rls(True)
        return current_user

    # Validate tenant membership. Imported here, not at module scope: the
    # module-level re-export is lazy to break the dependencies <-> tenant
    # isolation import cycle, and a module __getattr__ does NOT service a bare
    # global lookup from inside this module (only `module.attr` access from
    # outside), so the name must be resolved explicitly.
    from app.core.security.tenant_isolation import validate_tenant_access

    async with acquire_with_tenant(get_db_client().pool, str(tenant_id)) as conn:
        has_access = await validate_tenant_access(conn, current_user.id, tenant_id)

    if not has_access:
        logger.warning(
            f"Tenant membership check failed: user={current_user.id} tenant={tenant_id}"
        )
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Access denied to this tenant",
        )

    # Set context for the rest of the request
    from app.core.security.tenant_isolation import set_current_tenant_id, set_bypass_rls
    set_current_tenant_id(tenant_id)
    set_bypass_rls(False)

    return current_user


async def load_user_permissions(
    current_user: CurrentUser = Depends(get_current_user),
) -> CurrentUser:
    """
    Dependency that loads and caches user permissions.

    Use this when you need permission checking within endpoint logic.
    """
    tenant_id = current_user.tenant_id

    # Skip DB query for platform admins (they have all permissions)
    user_role = normalize_role(current_user.role)
    if user_role == UserRole.PLATFORM_ADMIN:
        all_perms = {p.value for p in Permission}
        current_user.set_permissions(all_perms)
        return current_user

    # Load permissions from database
    if tenant_id:
        async with acquire_with_tenant(
            get_db_client().pool, str(tenant_id)
        ) as conn:
            perms = await get_user_permissions(conn, current_user.id, tenant_id)
            current_user.set_permissions({p.value for p in perms})

    return current_user


# Re-export all for convenience
__all__ = [
    "CurrentUser",
    "get_db_pool",
    "get_db_client",
    "get_current_user",
    "get_optional_user",
    "require_admin",
    "require_admin_tenant",
    "require_platform_admin",
    "require_tenant_member",
    "load_user_permissions",
    # RBAC exports
    "UserRole",
    "Permission",
    "require_role",
    "require_permission",
]


# =============================================================================
# Day 8: Multi-permission check helper
# =============================================================================

def require_permissions(required_perms: list[str]):
    """
    Factory that creates a dependency requiring ANY of the listed permissions.

    Usage:
        @router.get("/", dependencies=[Depends(require_permissions(["read:logs", "admin:full"]))])
    """
    async def _check_permissions(
        current_user: CurrentUser = Depends(get_current_user),
    ) -> CurrentUser:
        user_perms = current_user._permissions or set()

        # Load permissions if not cached
        if not user_perms and current_user.tenant_id:
            async with acquire_with_tenant(
                get_db_client().pool, str(current_user.tenant_id)
            ) as conn:
                perms = await get_user_permissions(conn, current_user.id, current_user.tenant_id)
                user_perms = {p.value for p in perms}
                current_user.set_permissions(user_perms)

        # Platform admin has all permissions
        user_role = normalize_role(current_user.role)
        if user_role == UserRole.PLATFORM_ADMIN:
            return current_user

        # Check if user has any of the required permissions
        if not any(perm in user_perms for perm in required_perms):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Requires one of: {', '.join(required_perms)}",
            )

        return current_user

    return _check_permissions


# =============================================================================
# Day 8: Service factory functions for dependency injection
# =============================================================================

from app.domain.services.audit_logger import AuditLogger
from app.domain.services.suspension_service import SuspensionService
from app.domain.services.secrets_manager import SecretsManager
from app.core.security.emergency_access import EmergencyAccess
from app.core.config import get_settings


_audit_logger_service: AuditLogger | None = None
_suspension_service_instance: SuspensionService | None = None
_secrets_manager_service: SecretsManager | None = None
_emergency_access_service: EmergencyAccess | None = None


async def get_audit_logger(
    db_pool: asyncpg.Pool = Depends(get_db_pool),
) -> AuditLogger:
    """Factory for AuditLogger service"""
    global _audit_logger_service
    if _audit_logger_service is None:
        _audit_logger_service = AuditLogger(db_pool)
    return _audit_logger_service


async def get_suspension_service(
    db_pool: asyncpg.Pool = Depends(get_db_pool),
) -> SuspensionService:
    """Factory for SuspensionService"""
    global _suspension_service_instance
    if _suspension_service_instance is None:
        _suspension_service_instance = SuspensionService(db_pool, audit_logger=await get_audit_logger(db_pool))
    return _suspension_service_instance


async def get_secrets_manager(
    db_pool: asyncpg.Pool = Depends(get_db_pool),
) -> SecretsManager:
    """Factory for SecretsManager"""
    global _secrets_manager_service
    if _secrets_manager_service is None:
        settings = get_settings()
        master_key = (
            settings.effective_jwt_secret.encode()
            if settings.environment.lower() != "production" and settings.effective_jwt_secret
            else None
        )
        if master_key and len(master_key) not in (16, 24, 32):
            master_key = hashlib.sha256(master_key).digest()  # AES accepts only these lengths
        _secrets_manager_service = SecretsManager(db_pool, master_key=master_key)
    return _secrets_manager_service


async def get_emergency_access(
    db_pool: asyncpg.Pool = Depends(get_db_pool),
) -> EmergencyAccess:
    """Factory for EmergencyAccess service"""
    global _emergency_access_service
    if _emergency_access_service is None:
        _emergency_access_service = EmergencyAccess(db_pool)
    return _emergency_access_service
