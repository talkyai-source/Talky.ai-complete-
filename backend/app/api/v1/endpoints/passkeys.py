"""
Passkeys (WebAuthn) Endpoints — FIDO2 Credential Management & Login

Official References (verified March 2026):
  W3C WebAuthn Level 3 Candidate Recommendation (January 13, 2026):
    https://www.w3.org/TR/webauthn-3/
  OWASP Authentication Cheat Sheet:
    https://cheatsheetseries.owasp.org/cheatsheets/Authentication_Cheat_Sheet.html
  py_webauthn 2.7.1 (Duo Labs):
    https://github.com/duo-labs/py_webauthn

What this module does:
  Registration (authenticated):
    POST /auth/passkeys/register/begin    → Start registration, return options
    POST /auth/passkeys/register/complete → Verify and store credential

  Authentication (unauthenticated for begin, authenticated for complete):
    POST /auth/passkeys/login/begin       → Start authentication, return options
    POST /auth/passkeys/login/complete    → Verify and create session

  Management (authenticated):
    GET  /auth/passkeys                   → List user's passkeys
    PATCH /auth/passkeys/{passkey_id}     → Update display name
    DELETE /auth/passkeys/{passkey_id}    → Remove a passkey

Security controls (OWASP + W3C):
  - Registration requires authentication (user must be logged in)
  - All ceremonies use single-use challenges with 5-minute TTL
  - IP address tracking for anomaly detection
  - Sign count verification for clone detection
  - User verification required (biometric/PIN) for all operations
  - Rate limiting via slowapi (IP-level)
  - Audit logging of all passkey operations

Two-step login flow with fallback:
  1. Client calls POST /auth/passkeys/login/begin (or POST /auth/login for password)
  2. If passkey available, complete with POST /auth/passkeys/login/complete
  3. If password login: regular flow, MFA if enabled
  4. If user has both, UI shows "Sign in with passkey" + "Sign in with password"
"""

# NOTE: do NOT use `from __future__ import annotations` here. It makes
# all type annotations strings (PEP 563), which means FastAPI/Pydantic
# cannot resolve the request-body model classes when building the
# TypeAdapter — every route 500s with
#   PydanticUserError: TypeAdapter[...ForwardRef('LoginBeginRequest')...]
#     is not fully defined
# Python 3.12 supports `Optional[str]`, `dict[str, Any]`, `list[str]`
# natively, so the future import isn't needed for syntax anyway.

import logging
from contextlib import asynccontextmanager
from typing import Literal, Any, Optional

from fastapi import APIRouter, Body, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field

from app.api.v1.dependencies import CurrentUser, get_current_user, get_db_client
from app.api.v1.validation import ResourceUUID
from app.core.db_utils import acquire_with_tenant
from app.core.jwt_security import encode_access_token
from app.core.postgres_adapter import Client
from app.core.security.lockout import check_account_locked, record_login_attempt
from app.core.security.principal import load_current_principal, PrincipalUnavailable, account_hold_refusal, assert_expected_identity
from app.core.security.passkeys import (
    generate_authentication_options,
    generate_registration_options,
    get_allowed_origins,
    get_credential_by_id,
    get_user_credentials,
    store_credential,
    update_credential_display_name,
    update_credential_sign_count,
    delete_credential,
    verify_authentication,
    verify_registration,
)
from app.api.v1.endpoints.auth._shared import issue_cookie_auth, limiter
from app.core.security.sessions import (
    SESSION_COOKIE_NAME,
    create_session,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Rate limiter: the shared auth limiter, keyed by the real client IP. This
# module had its own Limiter keyed by get_remote_address, which behind nginx is
# always the proxy's loopback address: one 10/minute bucket for every visitor.
# ---------------------------------------------------------------------------

router = APIRouter(prefix="/auth/passkeys", tags=["passkeys"])

# ---------------------------------------------------------------------------
# Cookie settings (same as auth.py)
# ---------------------------------------------------------------------------
_COOKIE_MAX_AGE = 24 * 3600  # 24 hours


def _set_session_cookie(response: Response, raw_token: str) -> None:
    """Write the session token into an httpOnly Secure SameSite=Strict cookie."""
    response.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=raw_token,
        httponly=True,
        secure=True,
        samesite="strict",
        max_age=_COOKIE_MAX_AGE,
        path="/",
    )


def _get_client_ip(request: Request) -> str:
    """Extract the real client IP from the request (never the caller-supplied
    leftmost X-Forwarded-For entry; live-risk auth-2)."""
    from app.core.api_security_middleware import resolve_client_ip

    return resolve_client_ip(request)


def _get_user_agent(request: Request) -> Optional[str]:
    return request.headers.get("User-Agent")


def _validate_passkey_origin(request: Request) -> str:
    # Relying on the verifier's `expected_origin or RP_ORIGIN` default means
    # a misconfigured PASSKEY_RP_ORIGIN env (e.g. silently degraded to a
    # localhost value in prod) would still accept any RP_ORIGIN-shaped
    # request the verifier itself synthesised. Pinning the *inbound* Origin
    # against an explicit allowlist + passing it to the verifier closes that.
    origin = request.headers.get("origin")
    if not origin:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Origin header required for passkey ceremonies.",
        )
    if origin not in set(get_allowed_origins()):
        logger.warning(
            "passkey_origin_rejected origin=%s allowed=%s",
            origin, sorted(get_allowed_origins()),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Origin not permitted for passkey ceremonies.",
        )
    return origin


# ===========================================================================
# Request / Response Models
# ===========================================================================


class RegisterBeginRequest(BaseModel):
    """Start a passkey registration ceremony."""
    authenticator_type: str = Field(default="any", pattern="^(platform|cross-platform|any)$")
    display_name: Optional[str] = None  # User-friendly label (e.g., "Work MacBook")


class RegisterBeginResponse(BaseModel):
    """Registration options to pass to navigator.credentials.create()"""
    ceremony_id: str
    options: dict[str, Any]  # Parsed JSON options


class RegisterCompleteRequest(BaseModel):
    """Complete a passkey registration with the authenticator response."""
    ceremony_id: str
    credential_response: dict[str, Any]  # JSON from navigator.credentials.create()
    display_name: Optional[str] = None


class RegisterCompleteResponse(BaseModel):
    """Successful registration response."""
    passkey_id: str
    credential_id: str
    device_type: str
    backed_up: bool
    message: str


class LoginBeginRequest(BaseModel):
    """Start a passkey authentication ceremony."""
    email: Optional[str] = None  # Optional: for non-discoverable flow


class LoginBeginResponse(BaseModel):
    """Authentication options to pass to navigator.credentials.get()"""
    ceremony_id: str
    options: dict[str, Any]
    has_passkeys: bool  # Hint for UI: does this user have passkeys?


class LoginCompleteRequest(BaseModel):
    """Complete a passkey authentication with the authenticator response."""
    ceremony_id: str
    credential_response: dict[str, Any]  # JSON from navigator.credentials.get()


class LoginCompleteResponse(BaseModel):
    """Successful passkey login response (same format as regular auth)."""
    access_token: str
    token_type: str = "bearer"
    user_id: str
    email: str
    role: str
    tenant_id: Optional[str] = None
    business_name: Optional[str]
    minutes_remaining: Optional[int] = None
    minutes_state: Literal["known", "unlimited", "unavailable"] = "unavailable"
    message: str


class PasskeyItem(BaseModel):
    """A passkey in the user's list."""
    id: str
    credential_id: str
    display_name: str
    device_type: str
    backed_up: bool
    transports: list[str]
    created_at: str
    last_used_at: Optional[str]


class ListPasskeysResponse(BaseModel):
    """List of user's passkeys."""
    passkeys: list[PasskeyItem]
    count: int


class UpdatePasskeyRequest(BaseModel):
    """Update a passkey's display name."""
    display_name: str = Field(..., min_length=1, max_length=100)


class UpdatePasskeyResponse(BaseModel):
    """Successful update response."""
    passkey_id: str
    display_name: str
    message: str


# ===========================================================================
# Registration Endpoints (authenticated)
# ===========================================================================


@router.post("/register/begin", response_model=RegisterBeginResponse)
async def register_begin(
    request: Request,
    body: RegisterBeginRequest,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
) -> RegisterBeginResponse:
    """
    Begin passkey registration for the authenticated user.

    Returns WebAuthn options that the client should pass to
    navigator.credentials.create() to register a new passkey.

    The user can choose authenticator type:
      - "platform": Built-in authenticator (TouchID, Windows Hello)
      - "cross-platform": Roaming authenticator (YubiKey, phone as key)
      - "any": Either type
    """
    ip = _get_client_ip(request)
    ua = _get_user_agent(request)

    async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
        from app.core.security.credential_issuance import lock_authenticated_credential_change
        current = await lock_authenticated_credential_change(conn, request, current_user)
        options = await generate_registration_options(
            conn=conn,
            user_id=current_user.id,
            user_email=current_user.email,
            user_name=current_user.name,
            authenticator_type=body.authenticator_type,
            ip_address=ip,
            user_agent=ua,
            user_role=current["role"],
        )

    # Parse the JSON string to a dict for the response
    import json
    options_dict = json.loads(options.options_json)

    logger.info(
        "Passkey registration started: user=%s ceremony=%s type=%s",
        current_user.id, options.ceremony_id, body.authenticator_type
    )

    return RegisterBeginResponse(
        ceremony_id=options.ceremony_id,
        options=options_dict,
    )


@router.post("/register/complete", response_model=RegisterCompleteResponse)
async def register_complete(
    request: Request,
    body: RegisterCompleteRequest,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
) -> RegisterCompleteResponse:
    """
    Complete passkey registration by verifying the authenticator response.

    The client sends the credential response from navigator.credentials.create().
    We verify the attestation, store the credential, and return the passkey ID.
    """
    ip = _get_client_ip(request)
    expected_origin = _validate_passkey_origin(request)

    async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
        from app.core.security.credential_issuance import lock_authenticated_credential_change
        current = await lock_authenticated_credential_change(conn, request, current_user)
        # Verify the registration response
        try:
            verified = await verify_registration(
                conn=conn,
                ceremony_id=body.ceremony_id,
                credential_response=body.credential_response,
                expected_origin=expected_origin,
                ip_address=ip,
                expected_user_id=current_user.id,
            )
        except ValueError as e:
            logger.warning(
                "Passkey registration verification failed: user=%s error=%s",
                current_user.id, e
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Registration verification failed. The passkey could not be registered.",
            ) from e

        # Admin role AAGUID allowlist check. Privileged users
        # (tenant_admin / partner_admin / platform_admin) can only
        # enroll authenticators whose AAGUID is in the configured
        # allowlist (env: PASSKEY_ADMIN_AAGUID_ALLOWLIST). This stops
        # someone with a compromised admin session from registering a
        # rogue self-attesting software "authenticator" as their
        # second factor.
        from app.core.security.passkeys import check_admin_aaguid_allowed
        allowed, reason = check_admin_aaguid_allowed(current["role"], verified.aaguid)
        if not allowed:
            logger.warning(
                "passkey_admin_aaguid_rejected user=%s role=%s aaguid=%s reason=%s",
                current_user.id, current_user.role, verified.aaguid, reason,
            )
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "This authenticator is not on the approved list for "
                    "admin accounts. Contact your platform administrator "
                    "to request approval, or enroll a different authenticator."
                ),
            )

        # Store the verified credential
        display_name = body.display_name or verified.device_type
        passkey_id = await store_credential(
            conn=conn,
            user_id=current_user.id,
            credential=verified,
            display_name=display_name,
        )

    logger.info(
        "Passkey registered: passkey_id=%s user=%s credential=%s...",
        passkey_id, current_user.id, verified.credential_id[:16]
    )

    return RegisterCompleteResponse(
        passkey_id=passkey_id,
        credential_id=verified.credential_id,
        device_type=verified.device_type,
        backed_up=verified.backed_up,
        message="Passkey registered successfully.",
    )


# ===========================================================================
# Authentication Endpoints (unauthenticated begin, authenticated complete)
# ===========================================================================


class _PasskeyRejected(HTTPException):
    """Known passkey rejection whose failure accounting must commit."""


@asynccontextmanager
async def _passkey_login_transaction(pool):
    # The clone-detection delete, the consumed challenge and the failed-attempt
    # row must commit even though the public result is a 401 (same pattern as
    # auth/login.py). Unexpected/internal failures still roll back.
    rejection = None
    async with acquire_with_tenant(pool, None) as conn:
        try:
            yield conn
        except _PasskeyRejected as exc:
            rejection = exc
    if rejection is not None:
        raise rejection


@router.post("/login/begin", response_model=LoginBeginResponse)
@limiter.limit("10/minute")
async def login_begin(
    request: Request,
    body: LoginBeginRequest = Body(default_factory=LoginBeginRequest),
    db_client: Client = Depends(get_db_client),
) -> LoginBeginResponse:
    """
    Begin passkey authentication (login).

    This endpoint is UNAUTHENTICATED — it's the first step of the login flow.

    If email is provided, we look up their credentials and restrict
    allowCredentials to their registered passkeys.

    If email is NOT provided, we allow discoverable credentials (username-less
    login) where the authenticator presents the userHandle.
    """
    ip = _get_client_ip(request)
    ua = _get_user_agent(request)

    credential_ids: Optional[list[str]] = None
    user_id: Optional[str] = None

    # Both email and discoverable login begin before a tenant is known.
    async with acquire_with_tenant(db_client.pool, None) as conn:
        if body.email:
            # Look up user by email
            user_row = await conn.fetchrow(
                """
                SELECT id, passkey_count FROM user_profiles WHERE email = $1
                """,
                body.email.lower(),
            )

            if user_row and user_row["passkey_count"] > 0:
                user_id = str(user_row["id"])

                # Get their credential IDs
                creds = await get_user_credentials(conn, user_id)
                credential_ids = [c["credential_id"] for c in creds]
        # else: discoverable credential flow — no email, authenticator
        # identifies the user via userHandle in the response

        options = await generate_authentication_options(
            conn=conn,
            user_id=user_id,  # None for discoverable flow
            credential_ids=credential_ids,
            ip_address=ip,
            user_agent=ua,
            allow_discoverable=True,
        )

    # Parse the JSON
    import json
    options_dict = json.loads(options.options_json)

    logger.debug(
        "Passkey login started: ceremony=%s user=%s has_creds=%s",
        options.ceremony_id, user_id or "(discoverable)", bool(credential_ids)
    )

    # No-enumeration response: always claim has_passkeys=True regardless
    # of whether the email exists or has registered credentials. The
    # actual passkey enrollment status is only revealed at /login/complete
    # after the signed WebAuthn assertion is verified — that's where
    # the user is bound to identity, not here.
    #
    # The `allowCredentials` field in `options_dict` is empty for unknown
    # users (and for the discoverable flow), which is the same shape an
    # authenticator sees regardless. From the attacker's vantage point
    # the two cases are indistinguishable.
    return LoginBeginResponse(
        ceremony_id=options.ceremony_id,
        options=options_dict,
        has_passkeys=True,
    )


@router.post("/login/complete", response_model=LoginCompleteResponse)
@limiter.limit("10/minute")
async def login_complete(
    request: Request,
    response: Response,
    body: LoginCompleteRequest = Body(...),
    db_client: Client = Depends(get_db_client),
) -> LoginCompleteResponse:
    """
    Complete passkey authentication and create a session.

    This endpoint verifies the authenticator response and, on success,
    creates a full session (JWT + httpOnly cookie) just like password login.

    Supports both:
      - Non-discoverable: credential ID maps to known user
      - Discoverable: userHandle in response identifies the user
    """
    ip = _get_client_ip(request)
    ua = _get_user_agent(request)
    expected_origin = _validate_passkey_origin(request)

    # Extract credential ID from the response
    raw_credential_id = body.credential_response.get("id")
    if not raw_credential_id:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Missing credential ID in response.",
        )

    # The credential must be resolved before its owning tenant is known.
    async with _passkey_login_transaction(db_client.pool) as conn:
        # Look up the credential
        credential = await get_credential_by_id(conn, raw_credential_id)

        if not credential:
            logger.warning(
                "Passkey login failed: unknown credential_id=%s...", raw_credential_id[:16]
            )
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials.",
            )

        user_id = str(credential["user_id"])

        # Load user details. minutes_used intentionally omitted — see
        # auth.py / dependencies.py for the rationale; we compute live
        # from the calls table via compute_tenant_minutes_remaining.
        try:
            from app.core.security.credential_issuance import (
                lock_user_credential_issuance, require_current_passkey_ceremony,
            )
            await lock_user_credential_issuance(conn, user_id)
            credential = await get_credential_by_id(conn, raw_credential_id, for_update=True)
            if not credential or str(credential["user_id"]) != user_id:
                raise PrincipalUnavailable("credentials_changed")
            user_row = await load_current_principal(conn, user_id)
            assert_expected_identity(request, user_row)
            await require_current_passkey_ceremony(conn, user_id, body.ceremony_id)
        except PrincipalUnavailable as exc:
            hold = account_hold_refusal(exc)
            if hold is not None:
                # The passkey proof already succeeded; name the hold (D4-5).
                raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=hold) from exc
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials.",
            ) from exc

        # Check account lockout
        locked_until = await check_account_locked(conn, user_row["email"].lower())
        if locked_until is not None:
            await record_login_attempt(
                conn,
                email=user_row["email"],
                user_id=user_id,
                ip_address=ip,
                success=False,
                failure_reason="account_locked",
            )
            raise _PasskeyRejected(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials.",
            )

        # Verify the authentication response
        try:
            auth_result = await verify_authentication(
                conn=conn,
                ceremony_id=body.ceremony_id,
                credential_response=body.credential_response,
                credential_id=credential["credential_id"],
                credential_public_key=credential["credential_public_key"],
                current_sign_count=credential["sign_count"],
                expected_origin=expected_origin,
                ip_address=ip,
                expected_user_id=user_id,
            )
        except ValueError as e:
            await record_login_attempt(
                conn,
                email=user_row["email"],
                user_id=user_id,
                ip_address=ip,
                success=False,
                failure_reason="passkey_verification_failed",
            )
            logger.warning(
                "Passkey verification failed: user=%s error=%s", user_id, e
            )
            raise _PasskeyRejected(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid credentials.",
            ) from e

        # Update sign count
        if not await update_credential_sign_count(
            conn, credential["credential_id"], auth_result.new_sign_count,
            expected_sign_count=credential["sign_count"],
        ):
            raise HTTPException(status_code=401, detail="Invalid credentials.")

        # Record successful login
        await record_login_attempt(
            conn,
            email=user_row["email"],
            user_id=user_id,
            ip_address=ip,
            success=True,
        )

        # Update last_login_at
        await conn.execute(
            "UPDATE user_profiles SET last_login_at = NOW() WHERE id = $1",
            credential["user_id"],
        )

        # Create session
        raw_session_token, session_id = await create_session(
            conn,
            user_id=user_id,
            ip_address=ip,
            user_agent=ua,
            request=request,
            return_session_id=True,
        )

        # Build JWT
        tenant_id = str(user_row["tenant_id"]) if user_row["tenant_id"] else None
        token = encode_access_token(
            user_id=user_id,
            email=user_row["email"],
            role=user_row["role"],
            tenant_id=tenant_id,
            session_id=session_id,
        )

        # Factor consumption, session and refresh receipt commit together.
        await issue_cookie_auth(response, conn, user_id=user_id,
            email=user_row["email"], role=user_row["role"], tenant_id=tenant_id,
            session_id=session_id, ip=ip, user_agent=ua)

    # Set session cookie
    _set_session_cookie(response, raw_session_token)

    # Use the already-injected db_client instead of trying to import a
    # non-existent resolve_db_client helper (the original
    #   from app.api.v1.dependencies import resolve_db_client
    # was a typo for get_db_client AND unnecessary anyway since db_client
    # is already a Depends parameter on this endpoint).
    from app.services.scripts.tenant_minutes import compute_tenant_minutes_status
    meter = await compute_tenant_minutes_status(
        db_client.pool,
        str(user_row["tenant_id"]) if user_row["tenant_id"] else None,
    )

    logger.info(
        "Passkey login successful: user=%s credential=%s...",
        user_id, raw_credential_id[:16]
    )

    return LoginCompleteResponse(
        access_token=token,
        user_id=user_id,
        email=user_row["email"],
        role=user_row["role"],
        tenant_id=tenant_id,
        business_name=user_row["business_name"],
        **meter.allowance(),
        message="Login successful.",
    )


# ===========================================================================
# Management Endpoints (authenticated)
# ===========================================================================


@router.get("", response_model=ListPasskeysResponse)
async def list_passkeys(
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
) -> ListPasskeysResponse:
    """
    List all passkeys registered for the current user.

    Returns metadata about each passkey including:
      - Display name (user-assigned label)
      - Device type (singleDevice / multiDevice)
      - Backup status (backed_up indicates synced passkey)
      - Last used timestamp
    """
    async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
        credentials = await get_user_credentials(conn, current_user.id)

    passkeys = [
        PasskeyItem(
            id=str(c["id"]),
            credential_id=c["credential_id"],
            display_name=c["display_name"] or "Unnamed Passkey",
            device_type=c["device_type"],
            backed_up=c["backed_up"],
            transports=c["transports"] or [],
            created_at=c["created_at"].isoformat() if c["created_at"] else "",
            last_used_at=c["last_used_at"].isoformat() if c["last_used_at"] else None,
        )
        for c in credentials
    ]

    return ListPasskeysResponse(
        passkeys=passkeys,
        count=len(passkeys),
    )


@router.patch("/{passkey_id}", response_model=UpdatePasskeyResponse)
async def update_passkey(
    passkey_id: ResourceUUID,
    body: UpdatePasskeyRequest,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
) -> UpdatePasskeyResponse:
    """
    Update the display name of a passkey.

    Users can rename their passkeys to easily identify them
    (e.g., "Work MacBook", "iPhone 15", "YubiKey Nano").
    """
    async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
        success = await update_credential_display_name(
            conn, passkey_id, current_user.id, body.display_name
        )

        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Passkey not found.",
            )

    logger.info(
        "Passkey renamed: passkey_id=%s user=%s display_name=%s",
        passkey_id, current_user.id, body.display_name
    )

    return UpdatePasskeyResponse(
        passkey_id=passkey_id,
        display_name=body.display_name,
        message="Passkey renamed successfully.",
    )


@router.delete("/{passkey_id}")
async def delete_passkey(
    passkey_id: ResourceUUID,
    request: Request,
    current_user: CurrentUser = Depends(get_current_user),
    db_client: Client = Depends(get_db_client),
) -> dict[str, str]:
    """
    Delete a passkey.

    Removes the credential from the database and decrements the user's
    passkey_count. This does NOT revoke the credential from the authenticator
    itself (that's not possible via WebAuthn).
    """
    async with acquire_with_tenant(db_client.pool, current_user.tenant_id) as conn:
        from app.core.security.credential_issuance import lock_authenticated_credential_change
        await lock_authenticated_credential_change(conn, request, current_user)
        # Check if this is their last passkey
        count_result = await conn.fetchrow(
            "SELECT COUNT(*) as cnt FROM user_passkeys WHERE user_id = $1",
            current_user.id,
        )
        current_count = count_result["cnt"] if count_result else 0

        success = await delete_credential(conn, passkey_id, current_user.id)

        if not success:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Passkey not found.",
            )

    logger.info(
        "Passkey deleted: passkey_id=%s user=%s remaining=%d",
        passkey_id, current_user.id, current_count - 1
    )

    message = "Passkey deleted successfully."
    if current_count <= 1:
        message += " You have no remaining passkeys. Consider registering a new one."

    return {"detail": message}
