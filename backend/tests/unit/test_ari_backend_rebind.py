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
        _previous_ari_targets={}, _destroyed_channel_ids=set(), control_backend_identity="previous",
        _pending_outbound={}, _outbound_answer_setup_resources={},
        recovery_excluded_channel_ids=lambda: {"gone", "live", "media"},
        _active_sessions={"gone": object(), "live": object()},
        _ext_channels={"gone": "media"}, _bridges={"gone": "bridge"},
        _gateway_sessions={"gone": "gateway"}, _channel_varset_cache={"gone": "old"},
    )


@pytest.fixture
def moving_control(monkeypatch):
    from app.infrastructure.telephony.asterisk_adapter import AsteriskAdapter

    monkeypatch.setenv("ASTERISK_ARI_REBIND_ON_RECONNECT", "true")
    adapter = AsteriskAdapter(ari_host="pbx.example", ari_username="lab")
    adapter._control_backend_system = "first"
    adapter._control_backend_startup = "now"
    adapter._active_sessions["old"] = {"direction": "outbound"}
    adapter._ext_channels["old"] = "media"
    adapter._bridges["old"] = "bridge"
    seen = SimpleNamespace(node="second", inventory=[], requests=[], ended=AsyncMock(return_value=True))

    async def ari(method, path, **kwargs):
        seen.requests.append((method, path))
        if method == "GET" and path == "/asterisk/info":
            return info(seen.node)
        if method == "GET" and path == "/channels":
            return seen.inventory
        if method == "DELETE" and path.startswith("/channels/"):
            return 404, {}
        raise AssertionError("unexpected ARI request")

    monkeypatch.setattr(adapter, "_ari", ari)
    monkeypatch.setattr(lifecycle, "recover_orphaned_calls", AsyncMock())
    monkeypatch.setattr(lifecycle, "get_adapter", lambda: adapter)
    monkeypatch.setattr(lifecycle, "_on_call_ended", seen.ended)
    return adapter, seen


@pytest.mark.asyncio
@pytest.mark.parametrize("reused", [False, True])
async def test_local_watchdog_cannot_finalize_a_call_on_the_replacement(moving_control, reused):
    adapter, seen = moving_control
    if reused:
        seen.inventory.append({"id": "old"})
    await rebind_on_connect(adapter)
    seen.requests.clear()
    assert not await lifecycle._force_end_and_hangup("old")
    seen.ended.assert_not_awaited()
    assert seen.requests == []
    assert "old" not in adapter._termination_fenced_call_ids


@pytest.mark.asyncio
async def test_prior_media_and_transfer_legs_block_the_whole_hangup(moving_control):
    adapter, seen = moving_control
    adapter._transfers_by_target["target"] = SimpleNamespace(parent_id="old", target_id="target")
    adapter._pending_outbound["ringing"] = {}
    await rebind_on_connect(adapter)
    seen.node = "third"
    await rebind_on_connect(adapter)
    seen.requests.clear()
    for leg in ("media", "target", "ringing", "old"):
        assert not await adapter.hangup_many_confirmed(["fresh", leg])
    assert not seen.requests
    assert "fresh" not in adapter._termination_fenced_call_ids


@pytest.mark.asyncio
async def test_new_backend_does_not_inherit_old_destroyed_channel_evidence(moving_control):
    adapter, seen = moving_control
    adapter._destroyed_channel_ids.add("fresh")
    await rebind_on_connect(adapter)
    seen.requests.clear()
    assert await adapter.hangup_confirmed("fresh")
    assert seen.requests == [
        ("GET", "/asterisk/info"), ("DELETE", "/channels/fresh"), ("GET", "/asterisk/info"),
    ]
    assert adapter._control_backend_operations == 0


@pytest.mark.asyncio
async def test_changed_before_rebind_blocks_a_local_delete(moving_control):
    adapter, seen = moving_control
    assert not await adapter.hangup_confirmed("old")
    assert seen.requests == [("GET", "/asterisk/info")]
    assert adapter._control_backend_operations == 0


@pytest.mark.asyncio
async def test_move_during_close_cannot_confirm_absence(moving_control, monkeypatch):
    adapter, seen = moving_control
    seen.node = "first"
    request = adapter._ari

    async def switch(method, path, **kwargs):
        result = await request(method, path, **kwargs)
        if method == "DELETE":
            seen.node = "second"
        return result

    monkeypatch.setattr(adapter, "_ari", switch)
    assert not await lifecycle._force_end_and_hangup("old")
    assert ("DELETE", "/channels/old") in seen.requests
    assert adapter._control_backend_operations == 0
    seen.ended.assert_not_awaited()


@pytest.mark.asyncio
async def test_local_hangup_cannot_outlast_the_confirmation_budget(moving_control, monkeypatch):
    import asyncio

    adapter, seen = moving_control
    adapter._hangup_confirm_timeout_s = 0.05

    async def stall(method, path, **kwargs):
        seen.requests.append((method, path))
        await asyncio.sleep(20)

    monkeypatch.setattr(adapter, "_ari", stall)
    assert not await asyncio.wait_for(adapter.hangup_confirmed("old"), 1)
    assert seen.requests == [("GET", "/asterisk/info")]
    assert adapter._control_backend_operations == 0
    assert not adapter._transfer_setup_lock.locked()


@pytest.mark.asyncio
async def test_previous_backend_requires_the_exact_original_identity(moving_control):
    adapter, seen = moving_control
    await rebind_on_connect(adapter)
    seen.node = "first"
    await rebind_on_connect(adapter)
    seen.requests.clear()
    assert await adapter.hangup_confirmed("old")
    assert seen.requests == [
        ("GET", "/asterisk/info"), ("DELETE", "/channels/old"), ("GET", "/asterisk/info"),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/channels/media", "/channels/old?reason=normal", "/bridges/bridge"])
async def test_direct_cleanup_cannot_remove_previous_backend_resources(moving_control, path):
    from unittest.mock import Mock

    from app.domain.services.telephony.control_backend_identity import ControlBackendIdentityError

    adapter, _ = moving_control
    await rebind_on_connect(adapter)
    adapter._session = SimpleNamespace(request=Mock())
    with pytest.raises(ControlBackendIdentityError, match="control_backend_identity_mismatch"):
        await type(adapter)._ari(adapter, "DELETE", path)
    adapter._session.request.assert_not_called()


@pytest.mark.asyncio
async def test_local_hangup_waiting_for_transfer_does_not_follow_a_move(moving_control):
    import asyncio

    adapter, seen = moving_control
    async with adapter._transfer_setup_lock:
        job = asyncio.create_task(adapter.hangup_confirmed("old"))
        await asyncio.sleep(0)
        assert not job.done()
        await rebind_on_connect(adapter)
        seen.requests.clear()
    assert not await asyncio.wait_for(job, 1)
    assert not seen.requests
    assert adapter._control_backend_operations == 0


@pytest.mark.asyncio
async def test_local_hangup_on_single_server_keeps_the_existing_request_count(moving_control, monkeypatch):
    adapter, seen = moving_control
    monkeypatch.delenv("ASTERISK_ARI_REBIND_ON_RECONNECT")
    assert await adapter.hangup_confirmed("old")
    assert seen.requests == [("DELETE", "/channels/old")]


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


@pytest.mark.asyncio
async def test_owner_reports_event_stream_loss_without_relinquishing_the_lease(monkeypatch, caplog):
    import asyncio
    from contextlib import asynccontextmanager

    import aiohttp
    from fastapi import Response

    from app.api.v1.endpoints import health_owner
    from app.domain.services.telephony import adapter_registry
    from app.infrastructure.telephony.asterisk_adapter import AsteriskAdapter

    adapter = AsteriskAdapter()
    adapter._connected_flag = True
    monkeypatch.setattr(adapter_registry, "get_adapter", lambda: adapter)
    monkeypatch.setattr(health_owner, "this_process_owns_the_phones", lambda: True)
    monkeypatch.delenv("ASTERISK_ARI_REBIND_ON_RECONNECT", raising=False)
    reports = []

    async def sample():
        response = Response()
        result = await health_owner.owner_probe(response)
        reports.append((response.status_code, result.owner, result.call_control_connected))

    class Stream:
        closed = False

        def __aiter__(self):
            return self

        async def __anext__(self):
            await sample()
            raise ConnectionError("synthetic-private-websocket-detail")

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield Stream()

    @asynccontextmanager
    async def session(**kwargs):
        yield SimpleNamespace(ws_connect=connect)

    async def backoff(delay):
        await sample()
        adapter._stop_event.set()

    monkeypatch.setattr(aiohttp, "TCPConnector", lambda: None)
    monkeypatch.setattr(aiohttp, "ClientSession", session)
    monkeypatch.setattr(asyncio, "sleep", backoff)
    await sample()
    await asyncio.wait_for(adapter._ari_event_listener(), 2)
    assert reports == [(200, True, False), (200, True, True), (200, True, False)]
    assert adapter.connected
    assert "synthetic-private-websocket-detail" not in caplog.text
