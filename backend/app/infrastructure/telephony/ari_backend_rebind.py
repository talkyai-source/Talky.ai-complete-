"""Re-check the ARI peer after connecting through a moving address."""
import ipaddress
import logging
import os

logger = logging.getLogger(__name__)


def media_address(value, gateway: str, *, required: bool = True) -> str:
    if value and str(value).strip():
        return str(value)
    try:
        local = ipaddress.ip_address(gateway).is_loopback
    except ValueError:
        local = gateway == "localhost"
    if local:
        return "127.0.0.1"
    if required:
        raise RuntimeError("No RTP address supplied for the remote gateway")
    return ""


async def _identity(adapter) -> tuple[str, str]:
    info = await adapter._ari("GET", "/asterisk/info")
    if isinstance(info, dict):
        system, status = info.get("system"), info.get("status")
        if isinstance(system, dict) and isinstance(status, dict):
            node, started = system.get("entity_id"), status.get("startup_time")
            if all(isinstance(v, str) and v.strip() for v in (node, started)):
                return node, started
    raise RuntimeError("ARI identity unavailable on reconnect")


async def rebind_on_connect(adapter) -> None:
    if os.getenv("ASTERISK_ARI_REBIND_ON_RECONNECT", "").strip().lower() not in {
        "1", "true", "yes", "on",
    }:
        return
    before = adapter._control_backend_system, adapter._control_backend_startup
    observed = await _identity(adapter)
    if before == observed:
        return
    if adapter._control_backend_operations or adapter._control_backend_reconfiguring:
        raise RuntimeError("Cannot rebind during a control operation")
    adapter._control_backend_reconfiguring = True
    try:
        previous = dict(adapter._active_sessions)
        channels = await adapter._ari("GET", "/channels")
        if not isinstance(channels, list) or not all(
            isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
            for item in channels
        ):
            raise RuntimeError("ARI channel inventory unavailable on reconnect")
        if observed != await _identity(adapter):
            raise RuntimeError("ARI identity changed during inventory")
        live = {item["id"] for item in channels}
        adapter._control_backend_system, adapter._control_backend_startup = observed
        removed = 0
        for channel, session in previous.items():
            if channel not in live and adapter._active_sessions.get(channel) is session:
                adapter._active_sessions.pop(channel, None)
                adapter._ext_channels.pop(channel, None)
                adapter._bridges.pop(channel, None)
                adapter._gateway_sessions.pop(channel, None)
                removed += 1
        adapter._channel_varset_cache.clear()
        logger.warning("ari_backend_changed forgotten_sessions=%d", removed)
    finally:
        adapter._control_backend_reconfiguring = False

    # The normal recovery path checks ownership and its durable evidence.
    # Never substitute an empty channel list for confirmed termination.
    from app.domain.services.telephony.lifecycle import recover_orphaned_calls

    await recover_orphaned_calls()
