"""Standardized API error responses.

Every error response shares the same JSON shape:

    {
      "error": {
        "code":      "rate_limited",      # stable machine identifier
        "message":   "Too many requests", # human-readable, safe to show end users
        "details":   {...} | null,        # optional structured context
        "request_id": "<uuid>"            # correlation ID — same as X-Request-ID
      }
    }

Stable `code` values let clients branch on errors without scraping prose.
"""
from __future__ import annotations

import logging
import math
import time
from typing import Any

from asyncpg import CheckViolationError
from fastapi import FastAPI, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from slowapi.errors import RateLimitExceeded
from starlette.exceptions import HTTPException as StarletteHTTPException

from app.core.request_id_middleware import get_request_id
from app.core.retry_wait import wait_words
from app.core.db import DATABASE_RETRYABLE_ERRORS
from app.domain.services.appsumo.messages import LIMIT_MESSAGES, limit_code

logger = logging.getLogger(__name__)

_DATABASE_CAPACITY_ERRORS = DATABASE_RETRYABLE_ERRORS


def safe_exception_message(exc: BaseException, message: str = "The request could not be completed.") -> str:
    """Keep driver/provider text in correlated logs, never in HTTP detail.

    Password diagnostics are an exact finite public vocabulary. Unknown text,
    including an unexpected PasswordValidationError message, uses the caller's
    fixed fallback. The exception chain remains available to the 503 handler.
    """
    logger.warning("HTTP operation failed request_id=%s error_type=%s", get_request_id(),
                   type(exc).__name__, exc_info=(type(exc), exc, exc.__traceback__))
    from app.core.security.password import PasswordValidationError
    if type(exc) is PasswordValidationError and len(exc.args) == 1:
        public = {
            "Password cannot be empty.": "Password cannot be empty.",
            "Password must be at least 15 characters.": "Password must be at least 15 characters.",
            "Password cannot exceed 128 characters.": "Password cannot exceed 128 characters.",
            "Choose a password that is not commonly used.": "Choose a password that is not commonly used.",
        }
        if isinstance(exc.args[0], str) and exc.args[0] in public:
            return public[exc.args[0]]
    return message


def _database_capacity_cause(exc: BaseException) -> BaseException | None:
    """Keep retry semantics when a route wraps the driver error in HTTP 500."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, _DATABASE_CAPACITY_ERRORS):
            return exc
        exc = exc.__cause__ or exc.__context__
    return None


# Map HTTP status codes to stable error codes for HTTPException paths
# that don't supply their own.
_DEFAULT_CODES: dict[int, str] = {
    400: "bad_request",
    401: "unauthorized",
    403: "forbidden",
    404: "not_found",
    405: "method_not_allowed",
    409: "conflict",
    410: "gone",
    413: "payload_too_large",
    415: "unsupported_media_type",
    422: "validation_error",
    429: "rate_limited",
    500: "internal_error",
    502: "bad_gateway",
    503: "service_unavailable",
    504: "gateway_timeout",
}


def _envelope(
    *,
    code: str,
    message: str,
    details: Any | None = None,
) -> dict[str, Any]:
    return {
        "error": {
            "code": code,
            "message": message,
            "details": details,
            "request_id": get_request_id(),
        }
    }


def _tier_conflict(exc: BaseException) -> JSONResponse | None:
    for _ in range(6):
        code = limit_code(exc)
        if code is not None:
            return JSONResponse(status_code=409, headers={"Cache-Control": "no-store"},
                                content=_envelope(code=code, message=LIMIT_MESSAGES[code]))
        exc = exc.__cause__ or exc.__context__
        if exc is None:
            break
    return None


async def http_exception_handler(
    request: Request, exc: StarletteHTTPException
) -> JSONResponse:
    """Render HTTPException as the canonical envelope.

    `detail` can be either a string or a dict:
      - **str**  → goes into `message`; `code` falls back to the
        status-code default (e.g. "forbidden").
      - **dict** → recognised as a structured error. The handler
        promotes `code` (or legacy `error`) and `message` to the
        top of the envelope and puts every other key into `details`.
        Without this unwrap, dict details were stringified via
        `str(exc.detail)`, producing envelopes like
        `{"error":{"message":"{'error': 'x', ...}"}}` — a Python repr
        inside JSON that clients can't reliably parse.
    """
    if exc.status_code == 500:
        tier_error = _tier_conflict(exc)
        if tier_error is not None:
            return tier_error
        database_error = _database_capacity_cause(exc)
        if database_error is not None:
            return await db_pool_timeout_exception_handler(request, database_error)
    default_code = _DEFAULT_CODES.get(exc.status_code, "http_error")
    headers = dict(exc.headers or {})

    detail = exc.detail
    code = default_code
    details: Any | None = None

    if isinstance(detail, dict):
        raw_code = detail.get("code") or detail.get("error")
        if isinstance(raw_code, str) and raw_code.strip():
            code = raw_code.strip()
        raw_message = detail.get("message")
        if isinstance(raw_message, str) and raw_message.strip():
            message = raw_message
        else:
            message = code.replace("_", " ").capitalize()
        leftover = {k: v for k, v in detail.items() if k not in {"code", "error", "message"}}
        details = leftover or None
    else:
        message = str(detail) if detail is not None else default_code

    return JSONResponse(
        status_code=exc.status_code,
        content=_envelope(code=code, message=message, details=details),
        headers=headers,
    )


async def validation_exception_handler(
    request: Request, exc: RequestValidationError
) -> JSONResponse:
    # Keep the field diagnostics consumed by clients, never rejected inputs or
    # validator context (which can contain secrets and non-JSON exceptions).
    details = [
        {key: error[key] for key in ("type", "loc", "msg")}
        for error in exc.errors()
    ]
    return JSONResponse(
        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
        content=_envelope(
            code="validation_error",
            message="Request payload failed validation",
            details=details,
        ),
    )


async def rate_limit_exception_handler(
    request: Request, exc: RateLimitExceeded
) -> JSONResponse:
    from app.core.api_security_middleware import NUMBER_REQUEST_SUBMIT_PATH

    retry_after = _retry_after_seconds(request, exc)
    message = "Too many requests. Wait a moment and try again."
    if request.method == "POST" and request.url.path.rstrip("/") == NUMBER_REQUEST_SUBMIT_PATH:
        message = f"You have sent too many requests. Please try again in {wait_words(retry_after)}."
    return JSONResponse(
        status_code=status.HTTP_429_TOO_MANY_REQUESTS,
        content=_envelope(
            code="rate_limited",
            message=message,
            details={
                "limit": str(exc.detail) if exc.detail else None,
                "retry_after_seconds": retry_after,
            },
        ),
        headers={"Retry-After": str(retry_after)},
    )


async def db_pool_timeout_exception_handler(
    request: Request, exc: BaseException
) -> JSONResponse:
    # Pool exhaustion / DB unresponsive — this is a transient capacity
    # problem, not a client error or a code bug, so 503 (not 500) is the
    # correct signal for clients/load-balancers to back off and retry.
    logger.error("DB temporarily unavailable: %s", type(exc).__name__)
    return JSONResponse(
        status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        content=_envelope(
            code="service_unavailable",
            message="The service is temporarily overloaded. Please retry shortly.",
        ),
        headers={"Retry-After": "5"},
    )


async def unhandled_exception_handler(
    request: Request, exc: Exception
) -> JSONResponse:
    tier_error = _tier_conflict(exc)
    if tier_error is not None:
        return tier_error
    # The configured inner server-error boundary renders while CORS and the
    # request context are still active, then Starlette re-raises for reporting.
    # Its outer safety boundary sees the same exception after response start.
    # Reuse the request-local response so that repeat does not log/render twice.
    cached = getattr(request.state, "_talky_unhandled_error", None)
    if cached is not None and cached[0] is exc:
        return cached[1]
    database_error = _database_capacity_cause(exc)
    if database_error is not None:
        response = await db_pool_timeout_exception_handler(request, database_error)
        response.headers["Cache-Control"] = "no-store"
        request.state._talky_unhandled_error = (exc, response)
        return response
    # Never leak internal error details to clients. Operators get the full
    # traceback in logs (tagged with request_id) and Sentry.
    logger.exception("Unhandled exception in request handler")
    response = JSONResponse(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        # The outer ServerErrorMiddleware may render after inner middleware has
        # unwound. Its response still must not cache an authenticated failure.
        headers={"Cache-Control": "no-store"},
        content=_envelope(
            code="internal_error",
            message="An unexpected error occurred. Reference the request_id when reporting.",
        ),
    )
    request.state._talky_unhandled_error = (exc, response)
    return response


def _retry_after_seconds(request: Request, exc: RateLimitExceeded) -> int:
    window = getattr(request.state, "view_rate_limit", None)
    if window is not None:
        item, identifiers = window
        try:
            stats = request.app.state.limiter.limiter.get_window_stats(item, *identifiers)
            # Reset time by position, as slowapi does: `.reset_time` needs limits >= 3.
            return max(1, math.ceil(stats[0] - time.time()))
        except Exception as error:
            # The limit was reached even if its store can no longer report the reset.
            logger.warning("Rate limit window unavailable: %s", type(error).__name__)
            return item.get_expiry()

    # A manually raised limit may have no window. Keep the existing fallback.
    try:
        raw = str(exc.detail)
        amount, _, period = raw.partition("/")
        period_seconds = {
            "second": 1, "seconds": 1,
            "minute": 60, "minutes": 60,
            "hour": 3600, "hours": 3600,
            "day": 86400, "days": 86400,
        }.get(period.strip().lower(), 60)
        return max(1, period_seconds // max(1, int(amount)))
    except Exception:
        return 60


def register_error_handlers(app: FastAPI) -> None:
    """Wire all error handlers onto the FastAPI app."""
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(HTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_exception_handler)
    app.add_exception_handler(RateLimitExceeded, rate_limit_exception_handler)
    for error_type in _DATABASE_CAPACITY_ERRORS:
        app.add_exception_handler(error_type, db_pool_timeout_exception_handler)
    app.add_exception_handler(CheckViolationError, unhandled_exception_handler)
    app.add_exception_handler(Exception, unhandled_exception_handler)
