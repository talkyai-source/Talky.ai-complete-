"""Staff functions: missing records are named, and dates from the database can be compared."""
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from cryptography.hazmat.primitives.keywrap import aes_key_unwrap
from fastapi import HTTPException
import pytest

from app.api.v1 import dependencies
from app.api.v1.endpoints import emergency_access as routes, security_events
from app.core.security.emergency_access import EmergencyAccess
from app.domain.services import secrets_manager

STAFF = {"id": str(uuid4()), "permissions": ["emergency:admin"]}


def _service(result):
    @asynccontextmanager
    async def acquire():
        async def execute(sql, *args):
            return result
        yield SimpleNamespace(execute=execute)

    return EmergencyAccess(SimpleNamespace(acquire=acquire))


class _Audit:
    def __init__(self):
        self.actions = []

    async def log(self, **entry):
        self.actions.append(entry["action"])


async def _call(name, service, audit):
    if name == "deny":
        return await routes.deny_emergency_request(
            uuid4(), routes.EmergencyDenyRequest(reason="Not an emergency"), STAFF, service, audit)
    if name == "terminate":
        return await routes.terminate_emergency_session(uuid4(), "Finished", STAFF, service, audit)
    return await routes.complete_emergency_review(
        uuid4(), routes.EmergencyReviewRequest(notes="Reviewed with the team"), STAFF, service, audit)


@pytest.mark.asyncio
@pytest.mark.parametrize("name", ["deny", "terminate", "review"])
async def test_unknown_emergency_request_is_not_reported_as_done(name):
    audit = _Audit()
    with pytest.raises(HTTPException) as refused:
        await _call(name, _service("UPDATE 0"), audit)
    assert (refused.value.status_code, refused.value.detail) == (404, "Request not found")
    assert audit.actions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("name,done", [("deny", "denied"), ("terminate", "terminated"), ("review", "review_completed")])
async def test_known_emergency_request_is_still_changed_and_audited(name, done):
    audit = _Audit()
    assert (await _call(name, _service("UPDATE 1"), audit))[done] is True
    assert len(audit.actions) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("length", [32, 45, 96])
async def test_secrets_can_be_wrapped_outside_production_whatever_the_signing_key_length(monkeypatch, length):
    settings = SimpleNamespace(environment="staging", effective_jwt_secret="k" * length)
    monkeypatch.setattr(dependencies, "get_settings", lambda: settings)
    monkeypatch.setattr(dependencies, "_secrets_manager_service", None)
    manager = await dependencies.get_secrets_manager(SimpleNamespace())
    wrapped = manager._encrypt_dek(b"d" * 32)
    assert manager._decrypt_dek(wrapped) == b"d" * 32
    if length == 32:  # Data saved with a key that already worked stays readable.
        assert aes_key_unwrap(b"k" * 32, wrapped) == b"d" * 32


def _store(monkeypatch, module, rows):
    @asynccontextmanager
    async def acquire(*args, **kwargs):
        async def fetch(*query):
            return rows

        async def fetchrow(*query):
            return rows[0]
        yield SimpleNamespace(fetch=fetch, fetchrow=fetchrow)

    monkeypatch.setattr(module, "acquire_with_tenant", acquire)


@pytest.mark.asyncio
@pytest.mark.parametrize("days,status", [(5, "active"), (-5, "expired")])
async def test_stored_secret_with_an_expiry_can_be_listed_and_opened(monkeypatch, days, status):
    now = datetime.now(timezone.utc)
    row = {
        "secret_id": uuid4(), "tenant_id": uuid4(), "secret_type": "TENANT_API_KEY", "secret_name": "Example",
        "description": None, "version": 1, "created_at": now, "updated_at": now, "expires_at": now + timedelta(days=days),
        "last_accessed_at": None, "access_count": 0, "is_active": True, "is_compromised": False, "permissions": {},
        "rotated_from": None, "rotated_to": None, "revoked_at": None,
    }
    _store(monkeypatch, secrets_manager, [row])
    manager = secrets_manager.SecretsManager(SimpleNamespace(), master_key=b"k" * 32)
    listed = await manager.list_secrets(tenant_id=row["tenant_id"])
    opened = await manager.get_metadata(row["secret_id"], tenant_id=row["tenant_id"])
    assert [listed[0].status.value.lower(), opened.status.value.lower()] == [status, status]


@pytest.mark.asyncio
async def test_open_alerts_with_a_deadline_are_counted(monkeypatch):
    now = datetime.now(timezone.utc)
    rows = [{"severity": "HIGH", "sla_deadline": now + timedelta(hours=offset)} for offset in (-1, 1)]
    _store(monkeypatch, security_events, rows)
    monkeypatch.setattr(security_events, "_row_to_response", lambda row: SimpleNamespace(model_dump=lambda mode: {}))
    answer = await security_events.get_open_alerts(current_user={"id": str(uuid4()), "role": "platform_admin", "tenant_id": None}, db_pool=None)
    assert answer["overdue_count"] == 1
