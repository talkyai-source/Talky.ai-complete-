"""A database switchover must never look like an empty result."""
import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
from fastapi import FastAPI
import pytest

from app.core import db, error_handlers, postgres_adapter as adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [
    asyncpg.AdminShutdownError, asyncpg.CrashShutdownError,
    asyncpg.ReadOnlySQLTransactionError, asyncpg.ConnectionFailureError,
])
async def test_failover_is_retryable_for_http_and_both_adapters(monkeypatch, failure):
    app = FastAPI()
    error_handlers.register_error_handlers(app)
    result = await app.exception_handlers[failure](None, failure("server changed role"))
    assert result.status_code == 503
    assert result.headers["Retry-After"] == "5"
    connect = AsyncMock(side_effect=failure("server changed role"))
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(adapter, "_DATABASE_URL", "postgresql://localhost/test")
    monkeypatch.delenv("PG_ADAPTER_REUSE_CONNECTIONS", raising=False)
    for builder in (adapter.QueryBuilder(None, "calls"), adapter.RpcBuilder(None, "example")):
        with pytest.raises(failure):
            await builder._execute_async()
    assert connect.await_count == 2


def test_programming_and_local_file_errors_are_not_outages():
    assert not isinstance(FileNotFoundError(), db.DATABASE_RETRYABLE_ERRORS)
    assert not isinstance(asyncpg.UndefinedTableError(), db.DATABASE_RETRYABLE_ERRORS)
    assert not isinstance(asyncpg.InterfaceError("wrong driver usage"), db.DATABASE_RETRYABLE_ERRORS)


@asynccontextmanager
async def _broken_rollback(**kwargs):
    try:
        yield
    finally:
        # The driver checks connection validity before attempting rollback.
        raise asyncpg.InterfaceError("transaction can no longer be closed")


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["query", "rpc"])
@pytest.mark.parametrize("failure", [asyncpg.ConnectionDoesNotExistError, asyncio.CancelledError])
async def test_interruption_survives_adapter_cleanup(monkeypatch, kind, failure):
    conn = SimpleNamespace(transaction=_broken_rollback, execute=AsyncMock())
    acquire = AsyncMock(return_value=conn)
    release = AsyncMock()
    monkeypatch.setattr(adapter.adapter_connections, "acquire", acquire)
    monkeypatch.setattr(adapter.adapter_connections, "release", release)
    builder = adapter.QueryBuilder(None, "calls") if kind == "query" else adapter.RpcBuilder(None, "example")
    original = failure("interrupted")
    execute = AsyncMock(side_effect=original)
    monkeypatch.setattr(builder, "_execute_with_conn", execute)
    with pytest.raises(failure) as caught:
        await builder._execute_async()
    assert caught.value is original
    acquire.assert_awaited_once()
    execute.assert_awaited_once_with(conn)
    release.assert_awaited_once_with(conn, True)


@pytest.mark.asyncio
@pytest.mark.parametrize("read_only", [True, False])
async def test_interruption_survives_pooled_cleanup(monkeypatch, read_only):
    conn = SimpleNamespace(transaction=_broken_rollback, execute=AsyncMock())
    pool = SimpleNamespace(acquire=AsyncMock(return_value=conn), release=AsyncMock())
    monkeypatch.setattr(db, "get_read_pool" if read_only else "get_pool", lambda: pool)
    original = asyncpg.AdminShutdownError("interrupted")
    with pytest.raises(asyncpg.AdminShutdownError) as caught:
        async with (db.get_read_db() if read_only else db.get_db()) as session:
            assert session is conn
            raise original
    assert caught.value is original
    pool.release.assert_awaited_once_with(conn)


@pytest.mark.asyncio
async def test_unrelated_interface_error_is_not_reclassified(monkeypatch):
    conn = SimpleNamespace(transaction=_broken_rollback, execute=AsyncMock())
    pool = SimpleNamespace(acquire=AsyncMock(return_value=conn), release=AsyncMock())
    monkeypatch.setattr(db, "get_pool", lambda: pool)
    try:
        raise asyncpg.ConnectionDoesNotExistError("earlier failure in a different transaction")
    except asyncpg.ConnectionDoesNotExistError:
        with pytest.raises(asyncpg.InterfaceError):
            async with db.get_db():
                pass
    pool.release.assert_awaited_once_with(conn)
