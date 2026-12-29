"""A legacy query returns errors as text. Preserve only real database plan conflicts."""

import asyncio

import pytest
from asyncpg import CheckViolationError

from app.api.v1.resource_client import ResourceClient
from app.core.postgres_adapter import QueryBuilder
from app.domain.services.appsumo.messages import LIMIT_MESSAGES

pytestmark = pytest.mark.asyncio


@pytest.fixture
def database(monkeypatch):
    from app.core import adapter_connections
    from app.core.postgres_adapter import _NoopAsyncContext

    closed = []

    class Connection:
        def transaction(self):
            return _NoopAsyncContext()

        async def execute(self, *args):
            pass

    async def acquire(dsn):
        return Connection()

    async def release(conn, failed):
        closed.append(failed)

    async def fail(query, conn):
        await asyncio.sleep(0)
        raise query.test_failure

    monkeypatch.setattr(adapter_connections, "acquire", acquire)
    monkeypatch.setattr(adapter_connections, "release", release)
    monkeypatch.setattr(QueryBuilder, "_execute_with_conn", fail)
    return ResourceClient(None), closed


def _fault(text):
    err = CheckViolationError(text)
    err.message = text
    return err


@pytest.mark.parametrize("table", ["tenant_users", "campaigns", "calls"])
async def test_api_client_forwards_typed_conflicts_after_connection_cleanup(table, database):
    client, closed = database

    async def write(code):
        query = client.table(table).insert({})
        query.test_failure = _fault(code)
        with pytest.raises(CheckViolationError) as raised:
            await query._execute_async()
        assert raised.value is query.test_failure

    await asyncio.gather(*(write(code) for code in LIMIT_MESSAGES))
    assert closed == [True] * len(LIMIT_MESSAGES)


async def test_unrelated_errors_reads_and_other_tables_still_use_adapter_semantics(database):
    client, closed = database
    writes = client.table("campaigns").update({"status": "running"})
    with pytest.raises(CheckViolationError):
        writes.test_failure = _fault("deal_agents")
        await writes._execute_async()
    for query, reason in (
        (writes, _fault("other_constraint")),
        (writes, ValueError("deal_agents")),
        (client.table("campaigns").select("id"), _fault("deal_campaigns")),
        (client.table("tenants").insert({}), _fault("deal_campaigns")),
    ):
        query.test_failure = reason
        result = await query._execute_async()
        assert result.error == str(reason)
    assert closed == [True] * 5
