"""Re-check the ARI peer after connecting through a moving address."""
import ipaddress
import logging
import os
from urllib.parse import unquote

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


def rebind_enabled() -> bool:
    return os.getenv("ASTERISK_ARI_REBIND_ON_RECONNECT", "").strip().lower() in {
        "1", "true", "yes", "on",
    }


def local_targets(adapter) -> set[tuple[str, str]]:
    """Record only outstanding local resources, including transfer and setup legs."""
    targets = {("channels", channel) for channel in adapter.recovery_excluded_channel_ids()}
    targets.update(("bridges", bridge) for bridge in adapter._bridges.values() if bridge)
    for setup in (*adapter._pending_outbound.values(), *adapter._outbound_answer_setup_resources.values()):
        if bridge := setup.get("bridge_id"):
            targets.add(("bridges", str(bridge)))
    return targets


def retain_bindings(adapter, targets: set[tuple[str, str]]) -> None:
    """A stale local watchdog can outlive the adapter's active-session maps."""
    binding = adapter.control_backend_identity
    for target in targets:
        # An intermediate PBX must never take ownership of a previous peer's ID.
        adapter._previous_ari_targets.setdefault(target, binding)
    adapter._destroyed_channel_ids.clear()


def belongs_to_other_peer(adapter, resource: str, identifier: str) -> bool:
    prior = adapter._previous_ari_targets
    target = (resource, identifier)
    if target not in prior:
        return False
    expected = prior[target]
    return not expected or expected != adapter.control_backend_identity


def foreign_mutation(adapter, path: str) -> bool:
    parts = path.split("?", 1)[0].strip("/").split("/", 2)
    return len(parts) >= 2 and belongs_to_other_peer(adapter, parts[0], unquote(parts[1]))


async def rebind_on_connect(adapter) -> None:
    if not rebind_enabled():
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
        targets = local_targets(adapter)
        channels = await adapter._ari("GET", "/channels")
        if not isinstance(channels, list) or not all(
            isinstance(item, dict) and isinstance(item.get("id"), str) and item["id"]
            for item in channels
        ):
            raise RuntimeError("ARI channel inventory unavailable on reconnect")
        if observed != await _identity(adapter):
            raise RuntimeError("ARI identity changed during inventory")
        live = {item["id"] for item in channels}
        retain_bindings(adapter, targets | local_targets(adapter))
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
