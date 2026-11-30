"""An early far-side hang-up of an incoming call must not be logged at CRITICAL.

The fence line keeps CRITICAL for every other case; only the pair
(cause 16, no soft flag) with reason ``lifecycle_handoff_cancelled`` is WARNING.
"""
from __future__ import annotations

import logging

import pytest

from app.infrastructure.telephony.asterisk_adapter import AsteriskAdapter
from tests.unit.test_asterisk_preanswer_admission import (
    _ADAPTER_LOGGER,
    _REAL_CHANNEL,
    _allowed,
)


async def _fence(caplog, fields, reason):
    caplog.set_level("DEBUG", logger=_ADAPTER_LOGGER)
    adapter = AsteriskAdapter()
    adapter._inbound_admissions[_REAL_CHANNEL] = _allowed(_REAL_CHANNEL)
    adapter._active_sessions[_REAL_CHANNEL] = {
        "session_id": "gateway-1",
        "listen_port": 32000,
        "bridge_id": "bridge-1",
        "direction": "inbound",
    }
    adapter._schedule_failed_inbound_setup_cleanup = lambda *a, **k: None
    if fields is not None:
        await adapter._handle_ari_event(
            {"type": "ChannelHangupRequest", "channel": {"id": _REAL_CHANNEL}, **fields}
        )
    assert adapter.reject_pending_inbound_handoff(_REAL_CHANNEL, reason=reason)
    records = [
        r for r in caplog.records
        if r.name == _ADAPTER_LOGGER and r.getMessage().startswith("inbound_handoff_fenced")
    ]
    assert len(records) == 1, records
    return records[0]


@pytest.mark.asyncio
async def test_far_side_normal_clearing_during_handoff_is_warning(caplog):
    rec = await _fence(caplog, {"cause": 16}, "lifecycle_handoff_cancelled")
    assert rec.levelno == logging.WARNING
    assert rec.getMessage().endswith(
        "reason=lifecycle_handoff_cancelled cause=None cause_code=16 soft=-"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fields, reason",
    [
        ({"cause": 32, "soft": True}, "lifecycle_handoff_cancelled"),
        (None, "lifecycle_handoff_cancelled"),
        ({"cause": 16}, "pipeline_initialization_failed"),
    ],
)
async def test_every_other_fence_stays_critical(caplog, fields, reason):
    rec = await _fence(caplog, fields, reason)
    assert rec.levelno == logging.CRITICAL
