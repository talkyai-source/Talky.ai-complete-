"""A private recording disk can be drained without owning the phones."""
import asyncio
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import call_route_owner_gate
from app.domain.services import recording_checkpoint as checkpoint
from app.domain.services import recording_service, recording_spool
from app.domain.services.telephony import recording


@pytest.mark.asyncio
async def test_standby_uploads_only_ordinary_entries(monkeypatch):
    monkeypatch.setenv("TELEPHONY_ENABLED", "true")
    monkeypatch.setattr(recording, "_loop_may_run", lambda name: False)
    monkeypatch.setattr(call_route_owner_gate, "this_process_owns_the_phones", lambda: False)
    stamp = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
    pending = SimpleNamespace(key="p", created_at=stamp, awaiting=None, attempts=0)
    transfer = SimpleNamespace(key="t", created_at=stamp, awaiting="part", attempts=0)
    entries = {item.key: item for item in [pending, transfer]}
    monkeypatch.setattr(recording_spool, "list_entries", lambda: list(entries.values()))
    monkeypatch.setattr(recording_spool, "read_entry", entries.get)
    monkeypatch.setattr(recording_spool, "has_audio", lambda _: True)
    remove = Mock()
    monkeypatch.setattr(recording_spool, "remove_entry", remove)
    monkeypatch.setattr(recording_service, "_with_recording_pool_budget", lambda fn: fn)
    upload, finalize = AsyncMock(), AsyncMock()
    monkeypatch.setattr(recording, "process_spool_entry", upload)
    monkeypatch.setattr(recording, "_awaiting_finalizer", finalize)
    monkeypatch.delenv("RECORDING_SPOOL_MACHINE_LOCAL", raising=False)
    assert await recording._spool_pass() == 0
    upload.assert_not_awaited()
    monkeypatch.setenv("RECORDING_SPOOL_MACHINE_LOCAL", "true")
    assert await recording._spool_pass() == 1
    upload.assert_awaited_once_with(pending)
    finalize.assert_not_awaited()
    remove.assert_not_called()
    assert transfer.awaiting == "part"


@pytest.mark.asyncio
async def test_local_checkpoint_recovery_on_standby(monkeypatch):
    monkeypatch.setenv("RECORDING_SPOOL_MACHINE_LOCAL", "true")
    monkeypatch.setenv("TELEPHONY_ENABLED", "true")
    monkeypatch.setattr(checkpoint, "loop_may_run", lambda _: False)
    monkeypatch.setattr(checkpoint, "_ORPHAN_RECOVERY_DELAY_S", 0.001)
    monkeypatch.setattr(checkpoint, "_ORPHAN_RECOVERY_WINDOW_S", 0)
    recover = AsyncMock()
    monkeypatch.setattr(checkpoint, "recover_orphans", recover)
    await checkpoint._recover_once_when_owner(asyncio.Event(), checkpoint._now())
    recover.assert_awaited_once()
    monkeypatch.setenv("TELEPHONY_ENABLED", "false")
    await checkpoint._recover_once_when_owner(asyncio.Event(), checkpoint._now())
    recover.assert_awaited_once()
