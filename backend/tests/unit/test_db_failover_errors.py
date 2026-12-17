"""A database switchover must never look like an empty result."""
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
