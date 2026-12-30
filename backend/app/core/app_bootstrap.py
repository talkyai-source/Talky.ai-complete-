"""FastAPI application bootstrap helpers."""
from __future__ import annotations

import logging
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from starlette.middleware.errors import ServerErrorMiddleware

from app.api.v1.endpoints.auth import limiter
from app.core.api_security_middleware import APISecurityMiddleware
from app.core.call_route_owner_gate import StandbyCallRouteGate
from app.core.config import get_settings
from app.core.error_handlers import register_error_handlers, unhandled_exception_handler
from app.core.request_id_middleware import (
    CallIdLogFilter,
    RequestIdLogFilter,
    RequestIdMiddleware,
)
from app.core.security_headers_middleware import SecurityHeadersMiddleware
from app.core.session_security_middleware import SessionSecurityMiddleware
from app.core.security.csrf import CSRFMiddleware
from app.core.security.passkeys import _extra_origins
from app.core.tenant_middleware import TenantMiddleware


def configure_logging() -> None:
    """Configure application and noisy third-party loggers."""
    # Install PII redaction BEFORE any handler exists. It wraps
    # Logger.makeRecord, so it applies to every logger in the process --
    # journald, Sentry breadcrumbs, and any handler added later.
    #
    # This is the canonical install point. Installing it from the voice
    # pipeline modules instead left a real hole: groq.py logs full message
    # content (caller email, SSN) on a path that does not import them, so
    # that PII was reaching logs unredacted. Every process that configures
    # logging now gets redaction, including the dialer/cleanup/reminder
    # workers, which log lead phone numbers.
    try:
        from app.core.log_redact import install_pii_log_redaction
        install_pii_log_redaction()
    except Exception:  # noqa: BLE001 - logging must never fail to configure
        pass

    log_level = os.getenv("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, log_level, logging.INFO),
        format="%(asctime)s %(levelname)-8s [%(name)s] [req=%(request_id)s] [call=%(call_id)s] %(message)s",
        datefmt="%H:%M:%S",
        # force=True reclaims the root logger even if an earlier import (or
        # uvicorn) already attached a handler. Without it, basicConfig is a
        # silent no-op and our INFO level + format never take effect — which is
        # why the telephony pipeline's INFO logs (BRIDGE, originate, hangup,
        # the concurrency lease lifecycle) never reached journald and made the
        # 10/10 leak so hard to diagnose. This runs at import, BEFORE Sentry's
        # logging handler is added in lifespan, so Sentry capture is unaffected.
        force=True,
    )
    request_id_filter = RequestIdLogFilter()
    call_id_filter = CallIdLogFilter()
    for handler in logging.getLogger().handlers:
        handler.addFilter(request_id_filter)
        handler.addFilter(call_id_filter)
    for noisy in (
        "httpcore",
        "httpx",
        "hpack",
        "urllib3",
        "websockets",
        "opentelemetry",
        "groq._base_client",
        "groq",
    ):
        logging.getLogger(noisy).setLevel(logging.WARNING)


def configure_middleware(app: FastAPI) -> None:
    """Keep response wrappers outside every application security decision.

    Starlette prepends each added middleware, so registration is inside-out.
    The guard execution order remains API -> session -> tenant -> CSRF.
    """
    settings = get_settings()

    # The staff panel has its own address under our domain; passkeys already trust it.
    app.add_middleware(CSRFMiddleware, allowed_origins=[*settings.allowed_origins, *_extra_origins()])
    app.add_middleware(TenantMiddleware)
    app.add_middleware(SessionSecurityMiddleware)
    app.add_middleware(APISecurityMiddleware)
    # FastAPI's outermost error handler runs after request context is reset and
    # cannot pass its response back through CORS/security/correlation wrappers.
    # Render unexpected failures inside those wrappers using the same handler;
    # Starlette still re-raises for server reporting and never replaces a
    # response that has already started.
    app.add_middleware(ServerErrorMiddleware, handler=unhandled_exception_handler)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.allowed_origins,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"],
        allow_headers=[
            "Authorization",
            "Content-Type",
            "X-Requested-With",
            "Idempotency-Key",
            "X-Request-ID",
            "X-CSRF-Token",
            "X-Talky-Expected-User",
            "X-Talky-Expected-Tenant",
        ],
        expose_headers=["X-Request-ID"],
    )
    app.add_middleware(SecurityHeadersMiddleware)
    app.add_middleware(RequestIdMiddleware)
    app.add_middleware(StandbyCallRouteGate)

    app.state.limiter = limiter
    # Standardized error envelope + Retry-After on 429
    register_error_handlers(app)
    # Router mounting follows bootstrap; generate the contract lazily so it
    # describes the effective routes and the handlers registered above.
    from app.core.openapi_contract import install_openapi_contract
    install_openapi_contract(app)
