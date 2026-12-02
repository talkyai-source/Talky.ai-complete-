"""The old database client puts only a parsed UUID into its tenant setting.

``SET LOCAL`` takes no bind parameters, so the value is written into the SQL
text. Both places that do it must pass the value through ``_tenant_guc_value``;
for anything that is not a UUID no ``SET LOCAL`` runs at all and the call
answers with an error.
"""
from __future__ import annotations

from uuid import UUID

import pytest

from app.core import postgres_adapter
from app.core.postgres_adapter import QueryBuilder, RpcBuilder, _tenant_guc_value
from app.core.security import tenant_isolation as ti

TENANT_A = UUID("a1111111-1111-4111-8111-111111111111")


class NoTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def test_guc_value_is_the_canonical_uuid_string():
    assert _tenant_guc_value(TENANT_A) == str(TENANT_A)
    assert _tenant_guc_value(str(TENANT_A).upper()) == str(TENANT_A)


@pytest.mark.parametrize("bad", [
    "", None, "x' OR '1'='1", str(TENANT_A) + "'; DROP",
])
def test_guc_value_rejects_anything_that_is_not_a_uuid(bad):
    with pytest.raises(ValueError):
        _tenant_guc_value(bad)


class AdapterConn:
    def __init__(self):
        self.calls: list[tuple] = []

    async def execute(self, sql, *args):
        self.calls.append((sql, args))

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return []

    async def set_type_codec(self, *_a, **_k):
        return None

    async def close(self):
        return None

    def transaction(self):
        return NoTransaction()


def _use_connection(monkeypatch):
    conn = AdapterConn()

    async def fake_connect(_dsn, **_kwargs):
        return conn

    async def fake_with_conn(self, _conn):
        return postgres_adapter.PostgrestResponse(data=[])

    monkeypatch.setattr(postgres_adapter.asyncpg, "connect", fake_connect)
    monkeypatch.setattr(RpcBuilder, "_execute_with_conn", fake_with_conn)
    monkeypatch.setattr(QueryBuilder, "_execute_with_conn", fake_with_conn)
    return conn


def _set_calls(conn):
    return [s for s, _ in conn.calls if s.startswith("SET LOCAL")]


@pytest.fixture(autouse=True)
def _clean_tenant():
    ti.clear_tenant_context()
    yield
    ti.clear_tenant_context()


def _run(kind):
    if kind == "query":
        return QueryBuilder(None, "calls").select("id")._execute_async()
    return RpcBuilder(None, "increment_campaign_counter", {})._execute_async()


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["query", "rpc"])
async def test_valid_tenant_is_set_as_the_canonical_uuid(monkeypatch, kind):
    conn = _use_connection(monkeypatch)
    ti.set_current_tenant_id(str(TENANT_A).upper())
    await _run(kind)
    assert _set_calls(conn)[0] == f"SET LOCAL app.current_tenant_id = '{TENANT_A}'"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["query", "rpc"])
async def test_bad_tenant_value_executes_no_set_local(monkeypatch, kind):
    conn = _use_connection(monkeypatch)
    ti.set_current_tenant_id("x' OR '1'='1")
    response = await _run(kind)
    assert _set_calls(conn) == []
    assert response.error
