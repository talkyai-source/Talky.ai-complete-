"""Report AppSumo messages that were not applied. Reads two Redis counters, never the partner."""
from __future__ import annotations

import os

from app.domain.services.appsumo.delivery_health import REFUSED_ALERT_COUNT, read_failures


def _on(name: str) -> bool:
    return os.getenv(name, "").strip().casefold() in {"1", "true", "yes", "on", "y", "t"}


def _settings_missing() -> bool:
    """The API refuses every message then, before a counter could record it. Values are never reported."""
    needed = ["APPSUMO_PRODUCT_ID"] + ([] if _on("APPSUMO_CODE_REDEMPTION_ENABLED") else ["APPSUMO_PRIVATE_KEY"])
    return any(not os.getenv(name, "").strip() for name in needed)


async def check_appsumo_deliveries(redis) -> dict:
    """Absent while AppSumo is not connected, so it can never raise an alert there."""
    if not _on("APPSUMO_ENABLED"):
        return {}
    missing = _settings_missing()
    try:
        failed, refused = await read_failures(redis)
    except Exception:
        if not missing:
            return {"appsumo_events": {"status": "unavailable", "reason": "observation_unavailable"}}
        failed, refused = 0, 0
    signature = refused >= REFUSED_ALERT_COUNT
    return {"appsumo_events": {"status": "alert" if failed or signature or missing else "ok",
                               "failed": failed, "signature_refused": signature, "settings_missing": missing}}
