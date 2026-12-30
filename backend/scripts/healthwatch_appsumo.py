"""Report AppSumo messages that were not applied, or cannot arrive. Never contacts the partner."""
from __future__ import annotations

import asyncio
import os

from app.core.db_utils import acquire_with_tenant
from app.domain.services.appsumo.delivery_health import REFUSED_ALERT_COUNT, read_failures


def _on(name: str) -> bool:
    return os.getenv(name, "").strip().casefold() in {"1", "true", "yes", "on", "y", "t"}


def _settings_missing() -> bool:
    """The API refuses every message then, before a counter could record it. Values are never reported."""
    needed = ["APPSUMO_PRODUCT_ID"] + ([] if _on("APPSUMO_CODE_REDEMPTION_ENABLED") else ["APPSUMO_PRIVATE_KEY"])
    return any(not os.getenv(name, "").strip() for name in needed)


async def _licenses_in_use(pool) -> bool:
    """A failed read answers False: the payments check already reports the database itself."""
    try:
        async with asyncio.timeout(3), acquire_with_tenant(pool, None, timeout=1) as conn:
            return (await conn.fetchval("SELECT to_regclass('public.appsumo_licenses') IS NOT NULL")
                    and await conn.fetchval("SELECT EXISTS (SELECT FROM public.appsumo_licenses WHERE state='active')"))
    except Exception:
        return False


async def _buyers_expected(pool) -> bool:
    """An offer or a license exists. A failed read answers True, so missing settings still alert."""
    if pool is None:
        return True
    try:
        async with asyncio.timeout(3), acquire_with_tenant(pool, None, timeout=1) as conn:
            return bool(await conn.fetchval(
                "SELECT EXISTS (SELECT FROM public.appsumo_tiers) OR EXISTS (SELECT FROM public.appsumo_licenses)"))
    except Exception:
        return True


async def check_appsumo_deliveries(redis, pool=None) -> dict:
    """Absent while AppSumo is not connected, unless licenses still depend on its refund messages."""
    if not _on("APPSUMO_ENABLED"):
        if pool is None or not await _licenses_in_use(pool):
            return {}
        return {"appsumo_events": {"status": "alert", "failed": 0, "signature_refused": False,
                                   "settings_missing": False, "switched_off": True}}
    # Before the first offer nobody can buy, so missing settings alone are unfinished setup and not a fault.
    missing = _settings_missing()
    try:
        failed, refused = await read_failures(redis)
    except Exception:
        if not missing:
            return {"appsumo_events": {"status": "unavailable", "reason": "observation_unavailable"}}
        failed, refused = 0, 0
    signature = refused >= REFUSED_ALERT_COUNT
    if missing and not failed and not signature and not await _buyers_expected(pool):
        return {"appsumo_events": {"status": "ok", "failed": 0, "signature_refused": False,
                                   "settings_missing": True, "not_set_up_yet": True}}
    return {"appsumo_events": {"status": "alert" if failed or signature or missing else "ok",
                               "failed": failed, "signature_refused": signature, "settings_missing": missing}}
