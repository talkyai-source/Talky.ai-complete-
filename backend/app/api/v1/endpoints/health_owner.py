"""Owner probe: does this process own the phones right now?

``GET /api/v1/healthz/owner`` answers 200 in the call process that holds the
phone lock and 503 everywhere else: a standby call process, a call process
that lost the lock or whose claim has not been answered yet, and the dashboard
process (telephony off). A local HAProxy on each application server polls it
every second or two to send call routes to the owner, so it stays cheap and
honest: it reads in-process flags only (no database, no Redis, no
authentication). It sits in the health namespace, which the per-address rate
limit never applies to (``api_security_middleware.is_monitoring_path``), and
the standby call-route gate never refuses it.

The body names no server, address or lock holder. For Asterisk,
``call_control_connected`` requires a live event stream as well as the
adapter's connected flag. It does not decide lease ownership.
"""
from __future__ import annotations

from fastapi import APIRouter, Response, status
from pydantic import BaseModel

from app.core.call_route_owner_gate import this_process_owns_the_phones
from app.core.process_role import telephony_enabled

router = APIRouter(tags=["health"])


class OwnerProbeStatus(BaseModel):
    owner: bool
    telephony_enabled: bool
    call_control_connected: bool


def _call_control_connected() -> bool:
    try:
        from app.domain.services.telephony.adapter_registry import get_adapter

        adapter = get_adapter()
        return bool(
            adapter is not None
            and adapter.connected
            and getattr(adapter, "ari_events_connected", True)
        )
    except Exception:  # noqa: BLE001 - the probe never fails on this field
        return False


@router.get(
    "/healthz/owner",
    response_model=OwnerProbeStatus,
    responses={
        503: {
            "model": OwnerProbeStatus,
            "description": "This process does not own the phones (standby, lock lost, "
            "claim not answered yet, or telephony off).",
        }
    },
    openapi_extra={"security": []},
)
async def owner_probe(response: Response) -> OwnerProbeStatus:
    """200 when this process owns the phones right now, else 503."""
    response.headers["Cache-Control"] = "no-store"
    owner = this_process_owns_the_phones()
    if not owner:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return OwnerProbeStatus(
        owner=owner,
        telephony_enabled=telephony_enabled(),
        call_control_connected=_call_control_connected(),
    )
