"""Paired Asterisk must be listening for answers before it starts a new call."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import telephony_bridge as bridge
from app.core import readiness
from app.infrastructure.telephony.asterisk_adapter import AsteriskAdapter
from tests.unit.test_asterisk_outbound_supervised_transfer import (
    DEST,
    SWITCH,
    TRUNK,
    _live_outbound_adapter,
    _Rig,
)
from tests.unit.test_bridge_adapter_unavailable_and_line_record import (
    _body,
    _install,
    _internal_request,
)
from tests.unit.test_outbound_campaign_boundaries import _campaign, _install_call_path


@pytest.mark.asyncio
@pytest.mark.parametrize("stream", ["absent", "closed", "stopping"])
async def test_unavailable_stream_is_retryable_before_warmup(monkeypatch, stream):
    monkeypatch.setenv("TALKY_MULTI_SERVER", " yes ")
    adapter = AsteriskAdapter()
    adapter._connected_flag = True
    if stream != "absent":
        adapter._ari_event_socket = SimpleNamespace(closed=stream == "closed")
    if stream == "stopping":
        adapter._stop_event.set()
    _install(monkeypatch, owner=True, adapter=adapter)
    monkeypatch.setattr(readiness, "is_draining", lambda: True)
    assert adapter.connected and not adapter.ari_events_connected
    with pytest.raises(HTTPException) as caught:
        await bridge.make_call(_internal_request(), _body())
    assert caught.value.status_code == 503
    assert caught.value.detail["error"] == "telephony_adapter_unavailable"
    assert caught.value.headers == {"Retry-After": "2"}

    adapter._stop_event.clear()
    adapter._ari_event_socket = SimpleNamespace(closed=False)
    with pytest.raises(HTTPException) as recovered:
        await bridge.make_call(_internal_request(), _body())
    assert recovered.value.detail["error"] == "pod_draining"


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["stream", "ownership"])
async def test_loss_during_final_authorization_leaves_no_provider_obligation(monkeypatch, loss):
    monkeypatch.setenv("TALKY_MULTI_SERVER", "true")
    path = _install_call_path(monkeypatch, campaign_rows=[_campaign(), _campaign()])
    path.adapter.event_stream_ready_for_dial = True

    async def lose_before_dispatch(*args, **kwargs):
        if loss == "stream":
            path.adapter.event_stream_ready_for_dial = False
        else:
            path.state.is_telephony_owner = lambda: False

    monkeypatch.setattr(bridge, "_require_call_authority", lose_before_dispatch)
    with pytest.raises(HTTPException) as caught:
        await bridge.make_call(path.request, path.body)
    assert caught.value.status_code == 503
    assert caught.value.headers == {"Retry-After": "2"}
    assert caught.value.detail["error"] == (
        "telephony_adapter_unavailable" if loss == "stream" else "telephony_not_active_on_node"
    )
    assert "claim_intent" in path.events and "store_warmup" in path.events
    assert "originate" not in path.events and "register_cleanup" not in path.events
    assert not path.adapter.hangups and not path.state.warmups
    assert path.ended_sessions == [path.session]


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["750", DEST])
async def test_adapter_blocks_both_endpoints_until_stream_opens(monkeypatch, destination):
    monkeypatch.setenv("TALKY_MULTI_SERVER", "on")
    adapter = AsteriskAdapter()
    adapter._connected_flag = True
    adapter._ari = AsyncMock(return_value={"id": "local-test"})
    with pytest.raises(RuntimeError, match="asterisk_event_stream_unavailable"):
        await adapter.originate_call(destination, "lab", channel_id="local-test")
    adapter._ari.assert_not_awaited()
    assert not adapter._originated_channels
    adapter._ari_event_socket = SimpleNamespace(closed=False)
    try:
        assert await adapter.originate_call(destination, "lab", channel_id="local-test") == "local-test"
        adapter._ari.assert_awaited_once()
    finally:
        adapter._discard_originated_channel("local-test")


@pytest.mark.asyncio
async def test_single_server_preserves_existing_call_admission(monkeypatch):
    monkeypatch.delenv("TALKY_MULTI_SERVER", raising=False)
    adapter = AsteriskAdapter()
    adapter._connected_flag = True
    adapter._ari = AsyncMock(return_value={"id": "local-test"})
    try:
        assert await adapter.originate_call("750", "lab", channel_id="local-test") == "local-test"
        adapter._ari.assert_awaited_once()
    finally:
        adapter._discard_originated_channel("local-test")


@pytest.mark.asyncio
async def test_missing_stream_does_not_block_confirmed_hangup(monkeypatch):
    monkeypatch.setenv("TALKY_MULTI_SERVER", "true")
    adapter = AsteriskAdapter()
    adapter._connected_flag = True
    adapter._ari = AsyncMock(return_value=(404, {}))
    assert not adapter.ari_events_connected
    assert await adapter.hangup_confirmed("local-test")
    assert adapter._ari.await_args.args == ("DELETE", "/channels/local-test")


@pytest.mark.asyncio
@pytest.mark.parametrize("loss", ["before_create", "during_create"])
async def test_transfer_never_dials_and_releases_only_created_target(monkeypatch, loss):
    monkeypatch.setenv("TALKY_MULTI_SERVER", "1")
    monkeypatch.setenv(SWITCH, "true")
    adapter, parent = _live_outbound_adapter()
    rig = _Rig(adapter, parent)
    adapter._ari_event_socket = SimpleNamespace(closed=loss == "before_create")

    async def drop_on_create(method, path, **kwargs):
        response = await rig._ari(method, path, **kwargs)
        if path == "/channels/create":
            adapter._ari_event_socket.closed = True
        return response

    adapter._ari = drop_on_create
    result = await asyncio.wait_for(adapter.transfer(parent, DEST, "blind", trunk_endpoint=TRUNK), 2)
    assert result["status"] == "failed"
    if loss == "before_create":
        assert not rig.ari
    else:
        target = rig.calls("/channels/create")[0][2]["channelId"]
        assert [(method, path) for method, path, _ in rig.ari] == [
            ("POST", "/channels/create"),
            ("DELETE", f"/channels/{target}"),
        ]
    assert not adapter._transfers_by_parent and not adapter._transfers_by_target
    assert parent in adapter._active_sessions
