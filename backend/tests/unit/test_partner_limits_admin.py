"""Staff partner limits: who is a partner, what an unsaved one gets, what is refused."""
from __future__ import annotations

import asyncio
import uuid
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.endpoints import call_limits
from app.api.v1.endpoints.call_limits import PartnerLimitsSchema, get_partner_limits, update_partner_limits

ADMIN = SimpleNamespace(id=str(uuid.uuid4()), role="platform_admin")
ROW = uuid.uuid4()


class _Conn:
    def __init__(self, partner, row=None):
        self.partner, self.row, self.writes = partner, row, []

    async def fetchrow(self, sql, *args):
        if "white_label_partners" in sql:
            return {"business_name": "Synthetic Partner"} if self.partner else None
        if "FROM tenants" in sql:
            return {"business_name": "Synthetic workspace"}
        if sql.lstrip().startswith(("UPDATE", "INSERT")):
            self.writes.append(sql)
            return {"id": ROW, "partner_id": args[0], **PartnerLimitsSchema().model_dump()}
        return self.row

    async def execute(self, sql, *args):
        return "OK"


def _use(monkeypatch, conn):
    @asynccontextmanager
    async def acquire(pool, tenant_id):
        yield conn

    monkeypatch.setattr(call_limits, "acquire_with_tenant", acquire)


def _get(partner_id):
    return asyncio.run(get_partner_limits(partner_id, admin_user=ADMIN, db_client=SimpleNamespace(pool=None)))


def _put(partner_id):
    audit = SimpleNamespace(lock_transaction=AsyncMock(), log_in_transaction=AsyncMock())
    return asyncio.run(update_partner_limits(
        partner_id, PartnerLimitsSchema(), admin_user=ADMIN, db_client=SimpleNamespace(pool=None), audit_logger=audit))


def test_an_unsaved_partner_gets_every_standard_value_and_the_flag(monkeypatch):
    _use(monkeypatch, _Conn(partner=True))
    partner = uuid.uuid4()
    answer = _get(partner)
    assert answer == {"partner_id": str(partner), "partner_name": "Synthetic Partner",
                      **PartnerLimitsSchema().model_dump(mode="json"), "is_default": True}


@pytest.mark.parametrize("call", [_get, _put])
def test_a_workspace_that_is_not_a_partner_is_not_found_and_nothing_is_written(monkeypatch, call):
    conn = _Conn(partner=False)
    _use(monkeypatch, conn)
    with pytest.raises(HTTPException) as refused:
        call(uuid.uuid4())
    assert refused.value.status_code == 404
    assert refused.value.detail == "Partner not found"
    assert conn.writes == []


@pytest.mark.parametrize("values,message", [
    ({"aggregate_calls_per_minute": 50, "aggregate_calls_per_hour": 49},
     "The hourly limit cannot be below the per-minute limit."),
    ({"aggregate_calls_per_hour": 20000, "aggregate_calls_per_day": 19999},
     "The daily limit cannot be below the hourly limit."),
])
def test_a_longer_period_cannot_allow_fewer_calls(values, message):
    with pytest.raises(ValidationError, match=message):
        PartnerLimitsSchema(**values)


def test_equal_limits_are_accepted():
    PartnerLimitsSchema(aggregate_calls_per_minute=5, aggregate_calls_per_hour=5, aggregate_calls_per_day=5)


def test_a_save_drops_the_guards_cached_limits(monkeypatch):
    _use(monkeypatch, _Conn(partner=True))
    deleted = []

    class Redis:
        async def delete(self, key):
            deleted.append(key)

    monkeypatch.setattr(call_limits, "_redis_client", lambda: Redis())
    partner = uuid.uuid4()
    _put(partner)
    assert deleted == [f"callguard:limits:partner:{partner}"]


def test_a_cache_that_cannot_be_reached_does_not_fail_the_save(monkeypatch):
    _use(monkeypatch, _Conn(partner=True))

    class Redis:
        async def delete(self, key):
            raise ConnectionError("synthetic")

    monkeypatch.setattr(call_limits, "_redis_client", lambda: Redis())
    partner = uuid.uuid4()
    assert _put(partner) == {"id": ROW, "partner_id": partner, **PartnerLimitsSchema().model_dump()}
