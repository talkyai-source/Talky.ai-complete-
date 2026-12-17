"""A moving ARI address must not inherit the previous peer's sessions."""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domain.services.telephony import lifecycle
from app.infrastructure.telephony.ari_backend_rebind import media_address, rebind_on_connect


def info(node):
    return {"system": {"entity_id": node}, "status": {"startup_time": "now"}}


@pytest.fixture
def peer(monkeypatch):
    monkeypatch.setenv("ASTERISK_ARI_REBIND_ON_RECONNECT", "on")
    monkeypatch.setattr(lifecycle, "recover_orphaned_calls", AsyncMock())
    return SimpleNamespace(
        _ari=AsyncMock(), _control_backend_system="old", _control_backend_startup="now",
        _control_backend_operations=0, _control_backend_reconfiguring=False,
        _active_sessions={"gone": object(), "live": object()},
        _ext_channels={"gone": "media"}, _bridges={"gone": "bridge"},
        _gateway_sessions={"gone": "gateway"}, _channel_varset_cache={"gone": "old"},
    )


@pytest.mark.asyncio
async def test_rebind_prunes_only_absent_channels(peer):
    peer._ari.side_effect = [info("new"), [{"id": "live"}], info("new"), info("new")]
    await rebind_on_connect(peer)
    assert peer._control_backend_system == "new"
    assert set(peer._active_sessions) == {"live"}
    assert not any((peer._ext_channels, peer._bridges, peer._gateway_sessions,
                    peer._channel_varset_cache))
    await rebind_on_connect(peer)
    lifecycle.recover_orphaned_calls.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("answers", [
    [{}], [info("new"), None], [info("new"), [{}]],
    [info("new"), [], info("other")],
])
async def test_partial_or_moving_inventory_cannot_clear_live_calls(peer, answers):
    peer._ari.side_effect = answers
    with pytest.raises(RuntimeError):
        await rebind_on_connect(peer)
    assert peer._control_backend_system == "old"
    assert set(peer._active_sessions) == {"gone", "live"}
    assert not peer._control_backend_reconfiguring
    lifecycle.recover_orphaned_calls.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_off_and_control_operation_fenced(peer, monkeypatch):
    monkeypatch.delenv("ASTERISK_ARI_REBIND_ON_RECONNECT")
    await rebind_on_connect(peer)
    peer._ari.assert_not_awaited()
    monkeypatch.setenv("ASTERISK_ARI_REBIND_ON_RECONNECT", "on")
    peer._control_backend_operations = 1
    peer._ari.return_value = info("new")
    with pytest.raises(RuntimeError):
        await rebind_on_connect(peer)
    assert peer._control_backend_system == "old"


def test_remote_media_never_defaults_to_loopback():
    assert media_address("", "127.0.0.1") == "127.0.0.1"
    assert media_address(None, "10.10.1.1", required=False) == ""
    with pytest.raises(RuntimeError):
        media_address("", "10.10.1.1")
    assert media_address("10.10.1.2", "10.10.1.1") == "10.10.1.2"
