"""Routing database writes to the SIP reconciler must not touch local files."""
from unittest.mock import AsyncMock

import pytest

from app.api.v1.endpoints.telephony_sip import pjsip_apply_mode as mode, trunks
from app.infrastructure.telephony import pjsip_config_generator as generator


@pytest.mark.asyncio
@pytest.mark.parametrize("active", [True, False])
async def test_reconciler_never_applies_or_restores_locally(monkeypatch, active):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("TELEPHONY_ADAPTER", "asterisk")
    monkeypatch.setenv("TELEPHONY_PJSIP_APPLY_MODE", "reconciler")
    probes = []
    for name in ("apply_trunk_config", "remove_trunk_config", "request_pjsip_reload"):
        probe = AsyncMock()
        monkeypatch.setattr(generator, name, probe)
        probes.append(probe)
    row = {"id": "1", "is_active": active, "trunk_name": "example"}
    await trunks._sync_trunk_pjsip_config(row, active=active)
    await trunks._restore_trunk_config_file(row)
    for probe in probes:
        probe.assert_not_awaited()


def test_pending_only_until_proof(monkeypatch):
    row = {"is_active": True, "live_registration_status": "checking",
           "live_status_detail": "existing detail"}
    monkeypatch.delenv("TELEPHONY_PJSIP_APPLY_MODE", raising=False)
    assert not mode.reconciler_applies()
    assert mode.status_detail(row) == "existing detail"
    monkeypatch.setenv("TELEPHONY_PJSIP_APPLY_MODE", "reconciler")
    assert mode.status_detail(row) == "Pending apply on the SIP servers"
    for state in ("registered", "failed", "inactive"):
        assert mode.status_detail(dict(row, live_registration_status=state)) == "existing detail"


def test_misspelt_mode_cannot_enable_local_writes(monkeypatch):
    monkeypatch.setenv("TELEPHONY_PJSIP_APPLY_MODE", "reconcile")
    with pytest.raises(ValueError):
        mode.reconciler_applies()
