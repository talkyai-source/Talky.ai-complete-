"""Report AppSumo messages that were not applied. Reads two Redis counters, never the partner."""
from __future__ import annotations

import os

from app.domain.services.appsumo.delivery_health import REFUSED_ALERT_COUNT, read_failures


def _connected() -> bool:
    return os.getenv("APPSUMO_ENABLED", "").strip().casefold() in {"1", "true", "yes", "on", "y", "t"}


async def check_appsumo_deliveries(redis) -> dict:
    """Absent while AppSumo is not connected, so it can never raise an alert there."""
    if not _connected():
        return {}
    try:
        failed, refused = await read_failures(redis)
    except Exception:
        return {"appsumo_events": {"status": "unavailable", "reason": "observation_unavailable"}}
    signature = refused >= REFUSED_ALERT_COUNT
    return {"appsumo_events": {"status": "alert" if failed or signature else "ok",
                               "failed": failed, "signature_refused": signature}}
