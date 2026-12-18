"""Exercise PostgreSQL errors using only this test's own temporary sessions."""
import asyncio
import os
from urllib.parse import urlsplit

import asyncpg
import pytest

from app.core import db, postgres_adapter as adapter
from app.core.db import DATABASE_RETRYABLE_ERRORS


@pytest.mark.asyncio
async def test_shutdown_and_read_only_transaction():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local test PostgreSQL")
    async with asyncpg.create_pool(url, min_size=2, max_size=2) as pool:
        async with pool.acquire() as observer, pool.acquire() as session:
            async with observer.transaction(readonly=True):
                with pytest.raises(asyncpg.ReadOnlySQLTransactionError) as caught:
                    await observer.execute("CREATE TABLE failover_probe (n int)")
                assert isinstance(caught.value, DATABASE_RETRYABLE_ERRORS)
            pid = session.get_server_pid()
            running = asyncio.create_task(session.execute("SELECT pg_sleep(10)"))
            try:
                for _ in range(100):
                    if await observer.fetchval(
                        "SELECT state = 'active' FROM pg_stat_activity WHERE pid = $1", pid
                    ):
                        break
                    await asyncio.sleep(0.02)
                else:
                    pytest.fail("test session did not become active")
                assert await observer.fetchval("SELECT pg_terminate_backend($1)", pid)
                with pytest.raises(DATABASE_RETRYABLE_ERRORS):
                    await running
            finally:
                await asyncio.gather(running, return_exceptions=True)


@pytest.mark.asyncio
async def test_proxy_accepts_then_closes():
    def close(reader, writer):
        writer.close()

    async with await asyncio.start_server(close, "127.0.0.1", 0) as server:
        with pytest.raises(DATABASE_RETRYABLE_ERRORS):
            await asyncpg.connect(host="127.0.0.1", port=server.sockets[0].getsockname()[1],
                                  ssl=False, timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["primary", "replica", "query", "rpc"])
async def test_disconnect_inside_a_transaction_reaches_the_caller(monkeypatch, path):
    url = os.getenv("TEST_DATABASE_URL", "")
    parsed = urlsplit(url)
    if parsed.hostname not in {"127.0.0.1", "localhost"} or parsed.path != "/talky_test":
        pytest.skip("requires the isolated local talky_test database")

    async with asyncpg.create_pool(url, min_size=2, max_size=2) as pool:
        monkeypatch.setattr(db, "get_pool", lambda: pool)
        monkeypatch.setattr(db, "get_read_pool", lambda: pool)
        monkeypatch.setattr(adapter, "_DATABASE_URL", url)
        interrupted = []
        async with pool.acquire() as observer:
            async def interrupt(conn):
                pid = conn.get_server_pid()
                running = asyncio.create_task(conn.execute("SELECT pg_sleep(10)"))
                try:
                    async with asyncio.timeout(5):
                        while not await observer.fetchval(
                            "SELECT state = 'active' AND wait_event = 'PgSleep' "
                            "FROM pg_stat_activity WHERE pid = $1", pid,
                        ):
                            await asyncio.sleep(0.02)
                    assert await observer.fetchval("SELECT pg_terminate_backend($1)", pid)
                    interrupted.append(pid)
                    await running
                finally:
                    await asyncio.gather(running, return_exceptions=True)

            with pytest.raises(DATABASE_RETRYABLE_ERRORS):
                if path in {"primary", "replica"}:
                    async with (db.get_db() if path == "primary" else db.get_read_db()) as conn:
                        await interrupt(conn)
                else:
                    builder = (adapter.QueryBuilder(None, "calls") if path == "query"
                               else adapter.RpcBuilder(None, "example"))
                    monkeypatch.setattr(builder, "_execute_with_conn", interrupt)
                    await builder._execute_async()
            assert len(interrupted) == 1
            assert await observer.fetchval("SELECT 1") == 1
