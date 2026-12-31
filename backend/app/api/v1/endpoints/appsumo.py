"""Private AppSumo activation and signed partner callbacks."""
from __future__ import annotations

import asyncio
import logging
import time
from urllib.parse import parse_qsl
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr

from app.api.v1.appsumo_responses import (
    AppSumoClaimResult, AppSumoCodeReview, AppSumoOffer, AppSumoReceipt, AppSumoResumeResult, AppSumoSignedOut, BuyerResponse,
)
from app.api.v1.dependencies import CurrentUser, get_db_pool
from app.api.v1.endpoints.auth._shared import limiter
from app.core.config import Settings, get_settings
from app.core.container import get_container
from app.core.db_utils import acquire_with_tenant
from app.core.security.rbac import Permission, require_permission
from app.domain.services.appsumo import codes, delivery_health, oidc, webhook
from app.domain.services.appsumo.account import account_view, fresh_session
from app.domain.services.appsumo.catalog import UnmappedPlan
from app.domain.services.appsumo.licenses import (
    DealError, apply_change, claim, fingerprint, invited_emails, issue_ticket, require_invite_capacity,
    resume_prepaid,
)
from app.domain.services.appsumo.messages import MESSAGES

router = APIRouter(tags=["AppSumo"])
logger = logging.getLogger(__name__)
_NO_STORE = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}


def partner_settings(request: Request, settings: Settings = Depends(get_settings)) -> Settings:
    if not settings.appsumo_enabled:
        raise HTTPException(404, "Not found.", headers=_NO_STORE)
    automatic = not settings.appsumo_code_redemption_enabled
    if not settings.appsumo_product_id or (
        automatic and (not settings.appsumo_private_key or not settings.appsumo_private_key.get_secret_value().strip())
    ):
        raise HTTPException(503, "The license service is unavailable.", headers=_NO_STORE)
    if request.url.scheme != "https":
        raise HTTPException(403, "A secure connection is required.", headers=_NO_STORE)
    return settings


def workspace_settings(request: Request, settings: Settings = Depends(get_settings)) -> Settings:
    """A saved license and purchased minutes stay usable without any partner connection."""
    if request.url.scheme != "https":
        raise HTTPException(403, "A secure connection is required.", headers=_NO_STORE)
    return settings


def _intake_open(settings: Settings) -> bool:
    return settings.appsumo_enabled and settings.appsumo_intake_enabled


async def _body(request: Request) -> bytes:
    raw = bytearray()
    async for block in request.stream():
        if len(raw) + len(block) > webhook.MAX_BYTES:
            raise HTTPException(413, "Event is too large.", headers=_NO_STORE)
        raw.extend(block)
    return bytes(raw)


def _delivery_store():
    try:
        return get_container().redis
    except Exception:
        return None


@router.post("/billing/appsumo/webhooks", response_model=AppSumoReceipt)
async def receive_event(request: Request, settings: Settings = Depends(partner_settings), pool=Depends(get_db_pool)):
    """Verify the exact delivery, then acknowledge only after the database transaction commits."""
    if settings.appsumo_code_redemption_enabled:
        raise HTTPException(404, "Not found.", headers=_NO_STORE)
    signed = request.headers.getlist("x-appsumo-timestamp"), request.headers.getlist("x-appsumo-signature")
    marks = []
    ref = ""  # start of the stored key digest: support can match it, nobody can rebuild the key from it
    try:
        async with asyncio.timeout(8):
            raw = await _body(request)
            webhook.authenticate(raw, *signed, settings.appsumo_private_key.get_secret_value())
            marks.append(delivery_health.body_mark(raw))
            delivery = webhook.parse_delivery(raw, settings.appsumo_product_id)
            if delivery.change is not None:
                marks.append(delivery.change.receipt())
                ref = " ref=" + delivery.change.fingerprint.hex()[:8]
                async with acquire_with_tenant(pool, None, timeout=3) as conn:
                    result = await apply_change(conn, delivery.change)
                logger.info("AppSumo event=%s result=%s%s", delivery.event, result, ref)
    except HTTPException:
        raise
    except webhook.BadSignature:
        if webhook.looks_signed(*signed):
            await delivery_health.note_refused(_delivery_store())
        raise HTTPException(401, "Event authentication failed.", headers=_NO_STORE) from None
    except (UnmappedPlan, DealError) as exc:
        reason = "unmapped_plan" if isinstance(exc, UnmappedPlan) else str(exc)
        logger.warning("AppSumo event not applied reason=%s%s", reason, ref)
        await delivery_health.note_failed(_delivery_store(), marks[-1])
        if reason in {"invalid_payload", "invalid_reference", "invalid_change", "wrong_product"}:
            raise HTTPException(400, "Invalid license event.", headers=_NO_STORE) from None
        raise HTTPException(503, "The event needs reconciliation.", headers=_NO_STORE) from None
    except Exception as exc:
        # Neither provider messages nor SQL parameters belong in logs or error responses.
        logger.error("AppSumo event transaction failed error_type=%s", type(exc).__name__)
        if marks:
            await delivery_health.note_failed(_delivery_store(), marks[-1])
        raise HTTPException(503, "The license service is unavailable.", headers=_NO_STORE) from None
    await delivery_health.note_applied(_delivery_store(), marks)
    return {"success": True, "event": delivery.event}


def _client(settings: Settings) -> oidc.Client:
    if settings.appsumo_code_redemption_enabled:
        raise HTTPException(404, "Not found.", headers=_NO_STORE)
    try:
        return oidc.Client.configured(settings)
    except DealError:
        raise HTTPException(503, "Buyer activation is unavailable.", headers=_NO_STORE) from None


async def _logout_form(request: Request) -> str:
    media = request.headers.getlist("content-type")
    if len(media) != 1 or media[0].partition(";")[0].strip().lower() != "application/x-www-form-urlencoded":
        raise DealError("invalid_logout")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > 16_384:
            raise DealError("invalid_logout")
        body.extend(chunk)
    try:
        fields = parse_qsl(body.decode("ascii"), keep_blank_values=True, strict_parsing=True,
                           errors="strict", max_num_fields=1)
    except ValueError:
        raise DealError("invalid_logout") from None
    if len(fields) != 1 or fields[0][0] != "logout_token":
        raise DealError("invalid_logout")
    return fields[0][1]


async def _too_many_invalid_logouts(request: Request) -> bool:
    """Throttle verified failures only. A valid partner logout must always get through."""
    from app.core.api_security_middleware import resolve_client_ip

    try:
        async with asyncio.timeout(0.4):
            address = fingerprint(resolve_client_ip(request)).hex()
            bucket = f"appsumo:logout:invalid:{address}:{int(time.time()) // 60}"
            async with get_container().redis.pipeline(transaction=True) as batch:
                batch.incr(bucket)
                batch.expire(bucket, 120)
                failures, _ = await batch.execute()
            return failures > 10
    except Exception:
        # A missing limiter never turns a failed signature into a success.
        return False


@router.post(
    "/auth/appsumo/logout", response_model=AppSumoSignedOut,
    openapi_extra={"requestBody": {"required": True, "content": {
        "application/x-www-form-urlencoded": {"schema": {
            "type": "object", "required": ["logout_token"], "additionalProperties": False,
            "properties": {"logout_token": {"type": "string", "writeOnly": True}},
        }},
    }}},
)
async def partner_logout(request: Request, response: Response,
                         settings: Settings = Depends(partner_settings), pool=Depends(get_db_pool)):
    """Invalidate pending confirmations authenticated by AppSumo, without revoking a paid license."""
    client = _client(settings)
    try:
        async with asyncio.timeout(8):
            signed = await _logout_form(request)
            kid = oidc.logout_kid(signed)
            keys = await oidc.logout_keys.read(kid)
            try:
                event = oidc.verify_logout(signed, keys, client.client_id)
            except DealError:
                if await _too_many_invalid_logouts(request):
                    raise HTTPException(429, "Too many invalid requests.", headers=_NO_STORE) from None
                raise
            async with acquire_with_tenant(pool, None, timeout=2) as conn:
                stored = await conn.fetchval(
                    "SELECT public.appsumo_record_signout($1,$2,$3)", event.buyer, event.receipt, event.issued_at)
                if not stored:
                    raise DealError("invalid_logout")
    except HTTPException:
        raise
    except DealError as exc:
        if str(exc) == "invalid_logout":
            raise HTTPException(400, "Invalid sign-out request.", headers=_NO_STORE) from None
        raise HTTPException(503, "Sign-out verification is unavailable.", headers=_NO_STORE) from None
    except Exception as exc:
        logger.warning("AppSumo sign-out unavailable error_type=%s", type(exc).__name__)
        raise HTTPException(503, "Sign-out verification is unavailable.", headers=_NO_STORE) from None
    response.headers.update(_NO_STORE)
    return {"success": True}


def _single(request: Request, name: str) -> str:
    values = request.query_params.getlist(name)
    if len(values) != 1 or not values[0]:
        raise DealError("invalid_request")
    return values[0]


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=303, headers=_NO_STORE)


def _closed(client: oidc.Client) -> RedirectResponse:
    """The purchase stays recorded. The buyer can start again once activations reopen."""
    response = _redirect(client.destination + "?result=closed")
    _expire(response, oidc.SESSION)
    return response


def _expire(response: Response, name: str) -> None:
    response.delete_cookie(name, path="/", secure=True, httponly=True, samesite="lax")


@router.get("/auth/appsumo/offer", response_model=AppSumoOffer)
@limiter.limit("60/minute")
async def current_offer(request: Request, response: Response, settings: Settings = Depends(get_settings),
                        pool=Depends(get_db_pool)):
    """Approved public terms and whether new activations are open. No buyer or license data."""
    response.headers.update(_NO_STORE)
    if not _intake_open(settings):
        return {"open": False, "code_redemption": False, "tiers": []}
    try:
        async with asyncio.timeout(5), acquire_with_tenant(pool, None, timeout=2) as conn:
            tiers = await conn.fetch("SELECT * FROM public.appsumo_current_offers()")
    except Exception as exc:
        raise _safe_error(exc) from None
    return {"open": True, "code_redemption": settings.appsumo_code_redemption_enabled,
            "tiers": [dict(tier) for tier in tiers]}


@router.get("/auth/appsumo/redeem", status_code=303, response_class=RedirectResponse)
@limiter.limit("12/minute")
async def redeem(request: Request, settings: Settings = Depends(partner_settings), pool=Depends(get_db_pool)):
    """Start a short-lived AppSumo authorization. No caller-supplied return URL is accepted."""
    client = _client(settings)
    if not _intake_open(settings):
        return _closed(client)
    try:
        issuer = _single(request, "iss")
        ticket = _single(request, "appsumo_redemption")
        oidc.validate_start(issuer, ticket)
        async with acquire_with_tenant(pool, None) as conn:
            start = await oidc.begin(conn, client, issuer, ticket)
    except DealError:
        return _redirect(client.destination + "?result=invalid")
    except Exception as exc:
        logger.warning("AppSumo start failed error_type=%s", type(exc).__name__)
        return _redirect(client.destination + "?result=unavailable")
    response = _redirect(start.url)
    _expire(response, oidc.CLAIM)
    response.set_cookie(oidc.SESSION, start.cookie, max_age=600, httponly=True, secure=True, samesite="lax", path="/")
    return response


@router.get("/auth/appsumo/callback", status_code=303, response_class=RedirectResponse)
@limiter.limit("16/minute")
async def callback(request: Request, settings: Settings = Depends(partner_settings), pool=Depends(get_db_pool)):
    """Validate the response and set a private confirmation ticket. Never auto-link by email."""
    client = _client(settings)
    if not _intake_open(settings):
        return _closed(client)
    try:
        issuer = _single(request, "iss")
        state = _single(request, "state")
        browser = request.cookies.get(oidc.SESSION, "")
        async with acquire_with_tenant(pool, None) as conn:
            verifier, nonce = await oidc.consume(conn, issuer, state, browser)
    except DealError:
        return _redirect(client.destination + "?result=invalid")
    except Exception as exc:
        logger.warning("AppSumo state check failed error_type=%s", type(exc).__name__)
        return _redirect(client.destination + "?result=unavailable")

    ticket = None
    try:
        if "error" in request.query_params:
            result = "cancelled" if _single(request, "error") == "access_denied" else "unavailable"
        else:
            proof = await oidc.exchange(client, _single(request, "code"), verifier, nonce)
            async with acquire_with_tenant(pool, None) as conn:
                ticket = await issue_ticket(conn, proof.reference, proof.subject, proof.tier, issued_at=proof.issued_at)
            result = "confirm"
    except DealError as exc:
        result = {
            "already_bound": "bound", "missing_license": "missing", "inactive_license": "pending",
            "tier_mismatch": "pending", "partner_unavailable": "unavailable",
        }.get(str(exc), "invalid")
    except Exception as exc:
        logger.warning("AppSumo verification failed error_type=%s", type(exc).__name__)
        result = "unavailable"
    response = _redirect(client.destination + "?result=" + result)
    _expire(response, oidc.SESSION)
    if result == "confirm" and ticket:
        response.set_cookie(oidc.CLAIM, ticket, max_age=900, httponly=True, secure=True, samesite="lax", path="/")
    else:
        _expire(response, oidc.CLAIM)
    return response


class WorkspaceConfirmation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: UUID


class LicenseConfirmation(WorkspaceConfirmation):
    version: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")


read_billing = require_permission(Permission.BILLING_READ)
change_billing = require_permission(Permission.BILLING_UPDATE)


def _viewer(request: Request, user: CurrentUser):
    if getattr(request.state, "cross_tenant_access", False):
        raise DealError("owner_required")
    session = getattr(request.state, "authenticated_session_id", None)
    try:
        return UUID(str(user.tenant_id)), UUID(str(user.id)), UUID(str(session)) if session else None
    except ValueError:
        raise DealError("owner_required") from None


def _safe_error(exc: Exception) -> HTTPException:
    if isinstance(exc, DealError) and str(exc) in MESSAGES:
        code = str(exc)
        return HTTPException(
            403 if code in {"owner_required", "recent_login_required", "workspace_changed"} else 409,
            {"code": code, "message": MESSAGES[code]}, headers=_NO_STORE,
        )
    logger.error("AppSumo billing operation unavailable error_type=%s", type(exc).__name__)
    return HTTPException(503, {"code": "license_unavailable", "message": "License details are temporarily unavailable."},
                         headers=_NO_STORE)


class CodeSubmission(WorkspaceConfirmation):
    redemption_code: SecretStr = Field(min_length=1, max_length=64)


def _pending_ticket(request, settings, tenant, user, session):
    token = request.cookies.get(oidc.CLAIM)
    if not token:
        return None
    # API tickets are opaque URL-safe tokens. Never accept caller-supplied scope.
    if ":" in token:
        return "invalid"
    if settings.appsumo_code_redemption_enabled:
        return codes.ticket_scope(settings.appsumo_product_id, tenant, user, session) + token
    return token


@router.post("/billing/appsumo/code", response_model=AppSumoCodeReview)
@limiter.limit("6/minute")
async def review_code(body: CodeSubmission, request: Request, response: Response,
                      user: CurrentUser = Depends(change_billing), settings: Settings = Depends(partner_settings),
                      pool=Depends(get_db_pool)):
    """Check a private code without granting any minutes or returning it to the browser."""
    if not settings.appsumo_code_redemption_enabled:
        raise HTTPException(404, "Not found.", headers=_NO_STORE)
    try:
        if not _intake_open(settings):
            raise DealError("activation_closed")
        tenant, uid, session = _viewer(request, user)
        if body.tenant_id != tenant:
            raise DealError("workspace_changed")
        if user.role != "tenant_admin":
            raise DealError("owner_required")
        async with acquire_with_tenant(pool, None) as conn:
            if not await fresh_session(conn, session, uid):
                raise DealError("recent_login_required")
            token = await codes.review_code(conn, settings.appsumo_product_id, body.redemption_code.get_secret_value(),
                                            tenant, uid, session)
    except Exception as exc:
        raise _safe_error(exc) from None
    response.headers.update(_NO_STORE)
    response.set_cookie(oidc.CLAIM, token, max_age=900, httponly=True, secure=True, samesite="lax", path="/")
    return {"result": "review"}


async def _open_invitations(tenant_id: UUID) -> int | None:
    """They only explain the seat count, so the page never fails without them."""
    try:
        return len(await invited_emails(_delivery_store(), tenant_id))
    except Exception:
        return None


@router.get("/billing/appsumo", response_model=BuyerResponse)
async def license_overview(request: Request, response: Response, user: CurrentUser = Depends(read_billing),
                           settings: Settings = Depends(get_settings), pool=Depends(get_db_pool)):
    """Show terms and the current allowance for the authenticated workspace only."""
    response.headers.update(_NO_STORE)
    try:
        tenant_id, user_id, session_id = _viewer(request, user)
        admin = user.role == "tenant_admin"
        ticket = (_pending_ticket(request, settings, tenant_id, user_id, session_id)
                  if admin and settings.appsumo_enabled else None)
        async with acquire_with_tenant(pool, None) as conn:
            view = await account_view(conn, tenant_id, ticket=ticket)
            recent = admin and await fresh_session(conn, session_id, user_id)
        if view["counts"]:
            view["counts"]["invitations"] = await _open_invitations(tenant_id)
        if not settings.appsumo_enabled and view["status"] == "none" and not view["prepaid_resumed"]:
            return {"enabled": False}
        return {"enabled": True, "owner": admin, "recent_sign_in": recent, "intake_open": _intake_open(settings),
                "code_redemption": settings.appsumo_code_redemption_enabled, **view}
    except Exception as exc:
        raise _safe_error(exc) from None


async def _confirm(request, response, user, pool, body, settings):
    try:
        if isinstance(body, LicenseConfirmation) and not _intake_open(settings):
            raise DealError("activation_closed")
        tenant_id, user_id, session_id = _viewer(request, user)
        if body.tenant_id != tenant_id:
            raise DealError("workspace_changed")
        if user.role != "tenant_admin":
            raise DealError("owner_required")
        async with acquire_with_tenant(pool, None) as conn:
            if not await fresh_session(conn, session_id, user_id):
                raise DealError("recent_login_required")
            if isinstance(body, LicenseConfirmation):
                ticket = _pending_ticket(request, settings, tenant_id, user_id, session_id)
                if not ticket:
                    raise DealError("invalid_ticket")
                result = await claim(conn, ticket, tenant_id, user_id, expected_version=body.version,
                                     single_use=settings.appsumo_code_redemption_enabled)
                if result == "bound":
                    # A failure rolls back the ticket, license and minutes together.
                    await require_invite_capacity(conn, get_container().redis, tenant_id)
            else:
                result = await resume_prepaid(conn, tenant_id, user_id)
    except Exception as exc:
        raise _safe_error(exc) from None
    response.headers.update(_NO_STORE)
    if isinstance(body, LicenseConfirmation):
        _expire(response, oidc.CLAIM)
    return {"result": result}


@router.post("/billing/appsumo/claim", response_model=AppSumoClaimResult)
@limiter.limit("10/minute")
async def confirm_license(body: LicenseConfirmation, request: Request, response: Response,
                          user: CurrentUser = Depends(change_billing), pool=Depends(get_db_pool),
                          settings: Settings = Depends(partner_settings)):
    """Confirm the exact workspace and version previewed in this browser."""
    return await _confirm(request, response, user, pool, body, settings)


@router.post("/billing/appsumo/resume", response_model=AppSumoResumeResult)
@limiter.limit("10/minute")
async def confirm_prepaid(body: WorkspaceConfirmation, request: Request, response: Response,
                          user: CurrentUser = Depends(change_billing), pool=Depends(get_db_pool),
                          settings: Settings = Depends(workspace_settings)):
    """Opt into using purchased minutes after a refund. Blocked jobs stay blocked."""
    return await _confirm(request, response, user, pool, body, settings)
