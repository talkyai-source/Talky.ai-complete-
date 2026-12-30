"""Which call process owns the phones, and the standby call-route gate.

With two application servers only one call process holds the phone lock (the
phone owner, ``state_backend``); the other call process is a standby. Two
things read the answer here:

* ``GET /api/v1/healthz/owner`` (``app/api/v1/endpoints/health_owner.py``),
  which a local HAProxy on each application server polls to send call routes
  to the owner.
* ``StandbyCallRouteGate``, the outermost middleware. Setting
  ``TELEPHONY_STANDBY_CALL_ROUTE_GATE`` unset (default): it passes everything
  through and never asks who owns the phones. Set: in a call process that is
  not the owner, every call route answers 503 ``telephony_not_active_on_node``
  before any handler, authentication dependency, rate limit or database work.
  A WebSocket on a call route is refused during the handshake. Health checks,
  the owner probe and the media server's audio WebSocket are never refused.
  The owner is never refused, and the dashboard process (telephony off) is
  never gated: it does not serve call routes.

The owner check reads two in-process flags of the state backend; it never
calls Redis or the database.

``CALL_ROUTE_RULES`` is the one copy of the call-route set in the code: the
regular expressions the nginx site map uses to send a request to the call
process (``deploy/infra/nginx/api.talkleeai.com.conf``), matched against
``"<METHOD>:<path>"`` as nginx matches ``"$request_method:$uri"``. A unit test
compares the two, so they cannot drift apart silently.
"""
from __future__ import annotations

import logging
import os
import re

from starlette.responses import JSONResponse

from app.core.api_security_middleware import is_monitoring_path
from app.core.process_role import telephony_enabled

logger = logging.getLogger(__name__)

GATE_SETTING = "TELEPHONY_STANDBY_CALL_ROUTE_GATE"
NOT_ACTIVE_CODE = "telephony_not_active_on_node"
OWNER_PROBE_PATH = "/api/v1/healthz/owner"
# Same wait the originate path's own non-owner 503 asks for.
RETRY_AFTER_S = "2"
# WebSocket close code "try again later", used when the server cannot send an
# HTTP refusal during the handshake.
TRY_AGAIN_LATER = 1013

CALL_ROUTE_RULES = (
    r"^(GET|HEAD):/api/v1/healthz/(ready|deep)/?$",
    r"^[A-Z]+:/api/v1/sip/",
    r"^[A-Z]+:/api/v1/(twilio|vonage)/",
    r"^POST:/api/v1/calls/[^/]+/hangup/?$",
    r"^[A-Z]+:/api/v1/admin/inbound/controls/?$",
    r"^POST:/api/v1/admin/calls/[^/]+/terminate/?$",
    r"^POST:/api/v1/campaigns/[^/]+/(pause|stop)/?$",
    r"^POST:/api/v1/admin/campaigns/[^/]+/(pause|stop)/?$",
    r"^DELETE:/api/v1/campaigns/[^/]+/?$",
)
_CALL_ROUTES = tuple(re.compile(rule) for rule in CALL_ROUTE_RULES)

# The media server's audio WebSocket for a call this process set up.
_AUDIO_SOCKET_PREFIX = "/api/v1/sip/telephony/ws-audio/"

_ON = {"1", "true", "yes", "on"}


def gate_enabled() -> bool:
    return os.getenv(GATE_SETTING, "").strip().lower() in _ON


def is_call_route(method: str, path: str) -> bool:
    """True when nginx would send this request to the call process."""
    target = f"{method}:{path}"
    return any(rule.search(target) for rule in _CALL_ROUTES)


def is_exempt(path: str) -> bool:
    """Health checks, the owner probe and the media server's audio socket."""
    return (
        is_monitoring_path(path)
        or path == OWNER_PROBE_PATH
        or path.startswith(_AUDIO_SOCKET_PREFIX)
    )


def this_process_owns_the_phones() -> bool:
    """True only in a call process whose phone-lock claim was answered "yours".

    Reads ``telephony_ownership_decided()`` and ``is_telephony_owner()``, two
    in-process flags; never Redis, never the database. A Redis backend's flag
    starts True before its first claim is answered, hence the first read.
    """
    if not telephony_enabled():
        return False
    try:
        from app.domain.services.telephony.state_backend import get_state_backend

        backend = get_state_backend()
        return bool(backend.telephony_ownership_decided() and backend.is_telephony_owner())
    except Exception:  # noqa: BLE001 - an unreadable flag is not ownership
        return False


def refusal_response() -> JSONResponse:
    from app.core.request_id_middleware import get_request_id

    return JSONResponse(
        status_code=503,
        content={
            "error": {
                "code": NOT_ACTIVE_CODE,
                "message": "This call process does not hold the phone lock right now; try again shortly.",
                "details": None,
                "request_id": get_request_id(),
            }
        },
        headers={"Retry-After": RETRY_AFTER_S, "Cache-Control": "no-store"},
    )


class StandbyCallRouteGate:
    """Outermost ASGI middleware; see the module docstring."""

    def __init__(self, app) -> None:
        self.app = app
        # Read once: the stack is built on the first request, after start-up.
        self._active = gate_enabled() and telephony_enabled()
        if self._active:
            logger.info(
                "standby call-route gate on: call routes answer 503 %s while "
                "this call process does not hold the phone lock",
                NOT_ACTIVE_CODE,
            )

    async def __call__(self, scope, receive, send) -> None:
        if not self._active or scope["type"] not in ("http", "websocket"):
            await self.app(scope, receive, send)
            return
        # A WebSocket handshake is a GET, as nginx sees it.
        method = scope.get("method", "GET") if scope["type"] == "http" else "GET"
        path = scope.get("path", "")
        if (
            not is_call_route(method, path)
            or is_exempt(path)
            or this_process_owns_the_phones()
        ):
            await self.app(scope, receive, send)
            return
        if scope["type"] == "http":
            await refusal_response()(scope, receive, send)
        elif "websocket.http.response" in scope.get("extensions", {}):
            # Refused during the handshake with the same 503 and body.
            await refusal_response()(scope, receive, send)
        else:
            await send({"type": "websocket.close", "code": TRY_AGAIN_LATER, "reason": NOT_ACTIVE_CODE})
