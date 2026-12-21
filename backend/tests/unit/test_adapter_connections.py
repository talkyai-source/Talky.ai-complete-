"""Executor saturation and a lost connection must not replay writes."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import threading
from unittest.mock import AsyncMock, Mock

import pytest

from app.core import adapter_connections, db, postgres_adapter as adapter


@pytest.mark.asyncio
@pytest.mark.parametrize("reuse", ["false", "true"])
@pytest.mark.parametrize("factory", [adapter.QueryBuilder, adapter.RpcBuilder])
async def test_retryable_timeout_exits_without_a_second_attempt(monkeypatch, factory, reuse):
    monkeypatch.setenv("PG_ADAPTER_REUSE_CONNECTIONS", reuse)
    builder = factory(None, "example")
    attempt = AsyncMock(side_effect=db.DatabasePoolTimeoutError("busy"))
    monkeypatch.setattr(builder, "_execute_async", attempt)
    with pytest.raises(db.DatabasePoolTimeoutError, match="busy"):
        builder._run_sync()
    attempt.assert_awaited_once()


def test_saturated_executor_cancels_the_queued_write(monkeypatch):
    monkeypatch.setattr(db, "_ACQUIRE_TIMEOUT_S", 0.05)
    waiting = threading.Event()
    operation = AsyncMock()
    with ThreadPoolExecutor(max_workers=1) as pool:
        blocker = pool.submit(waiting.wait, 3)
        try:
            with pytest.raises(db.DatabasePoolTimeoutError, match="workers busy"):
                adapter_connections.run_on_worker(pool, operation)
        finally:
            waiting.set()
        assert blocker.result()
    operation.assert_not_called()


def test_stalled_operation_loses_its_connection_and_loop_closes(monkeypatch):
    monkeypatch.setenv("PG_ADAPTER_REUSE_CONNECTIONS", "true")
    monkeypatch.setattr(db, "_ACQUIRE_TIMEOUT_S", 0.05)
    monkeypatch.setenv("PG_STATEMENT_TIMEOUT_MS", "50")
    connection = Mock()
    connection.is_closed.return_value = False
    monkeypatch.setattr(adapter.asyncpg, "connect", AsyncMock(return_value=connection))
    monkeypatch.setattr(db, "_register_jsonb_codecs", AsyncMock())
    loops = []

    async def stall():
        loops.append(asyncio.get_running_loop())
        await adapter_connections.acquire("example")
        await asyncio.sleep(10)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with pytest.raises(db.DatabasePoolTimeoutError, match="operation timed out"):
            adapter_connections.run_on_worker(pool, stall)
        connection.terminate.assert_called_once()
    assert loops[0].is_closed()


def test_failed_reset_retains_committed_result_but_never_reuses_session(monkeypatch):
    monkeypatch.setenv("PG_ADAPTER_REUSE_CONNECTIONS", "true")
    connections = [Mock(), Mock()]
    for connection in connections:
        connection.is_closed.return_value = False
        connection.is_in_transaction.return_value = False
        connection.reset = AsyncMock(side_effect=ConnectionResetError)
    monkeypatch.setattr(adapter.asyncpg, "connect", AsyncMock(side_effect=connections))
    monkeypatch.setattr(db, "_register_jsonb_codecs", AsyncMock())

    async def operation():
        conn = await adapter_connections.acquire("example")
        await adapter_connections.release(conn, False)
        return conn

    with ThreadPoolExecutor(max_workers=1) as pool:
        for conn in connections:
            assert adapter_connections.run_on_worker(pool, operation) is conn
            conn.terminate.assert_called_once()


def test_stalled_reset_after_commit_does_not_report_a_retryable_write(monkeypatch):
    monkeypatch.setenv("PG_ADAPTER_REUSE_CONNECTIONS", "true")
    monkeypatch.setattr(db, "_ACQUIRE_TIMEOUT_S", 0.05)
    monkeypatch.setenv("PG_STATEMENT_TIMEOUT_MS", "50")
    connection = Mock()
    connection.is_closed.return_value = False
    connection.is_in_transaction.return_value = False

    async def stalled_reset(*, timeout):
        assert timeout == db._ACQUIRE_TIMEOUT_S
        await asyncio.sleep(10)

    connection.reset = AsyncMock(side_effect=stalled_reset)
    monkeypatch.setattr(adapter.asyncpg, "connect", AsyncMock(return_value=connection))
    monkeypatch.setattr(db, "_register_jsonb_codecs", AsyncMock())
    committed = []

    async def write():
        conn = await adapter_connections.acquire("example")
        committed.append(1)
        await adapter_connections.release(conn, False)
        return "stored"

    with ThreadPoolExecutor(max_workers=1) as pool:
        assert adapter_connections.run_on_worker(pool, write) == "stored"
    assert committed == [1]
    connection.reset.assert_awaited_once()
    connection.terminate.assert_called_once()
