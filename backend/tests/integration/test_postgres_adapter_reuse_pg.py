"""Isolated synchronous executor tests on the local PostgreSQL test instance."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import os
from uuid import uuid4

import asyncpg
import pytest

from app.core import adapter_connections, postgres_adapter as adapter
from app.core.security import tenant_isolation as context


class Probe(adapter.QueryBuilder):
    async def _execute_with_conn(self, conn):
        return await conn.fetchrow(
            "SELECT pg_backend_pid() AS pid, current_setting('app.current_tenant_id') AS tenant, "
            "current_setting('app.bypass_rls') AS bypass, "
            "current_setting('statement_timeout') AS duration, "
            "current_setting('lock_timeout') AS lock_wait, $1::jsonb AS payload",
            {"test": [1, 2]},
        )


@pytest.mark.asyncio
async def test_context_and_reconnect(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local test PostgreSQL")
    monkeypatch.setenv("PG_ADAPTER_REUSE_CONNECTIONS", "true")
    monkeypatch.setenv("PG_STATEMENT_TIMEOUT_MS", "4321")
    monkeypatch.setenv("PG_LOCK_TIMEOUT_MS", "876")
    monkeypatch.setattr(adapter, "_DATABASE_URL", url)
    tenants = [str(uuid4()), str(uuid4()), None]
    previous = context.get_current_tenant_id(), context.get_bypass_rls()
    with ThreadPoolExecutor(max_workers=1) as pool:
        monkeypatch.setattr(adapter, "_SYNC_EXECUTOR", pool)
        try:
            pids = set()
            context.set_bypass_rls(False)
            for tenant in tenants:
                context.set_current_tenant_id(tenant)
                row = Probe(None, "probe")._run_sync()
                assert row["tenant"] == (tenant or "00000000-0000-0000-0000-000000000000")
                assert row["bypass"] == "false"
                assert row["duration"] == "4321ms" and row["lock_wait"] == "876ms"
                assert row["payload"] == {"test": [1, 2]}
                pids.add(row["pid"])
            assert len(pids) == 1
            observer = await asyncpg.connect(url)
            try:
                assert await observer.fetchval("SELECT pg_terminate_backend($1)", row["pid"])
            finally:
                await observer.close()
            try:
                fresh = Probe(None, "probe")._run_sync()
            except adapter.DATABASE_RETRYABLE_ERRORS:
                fresh = Probe(None, "probe")._run_sync()
            assert fresh["pid"] not in pids
        finally:
            context.set_current_tenant_id(previous[0])
            context.set_bypass_rls(previous[1])
            adapter_connections.run_on_worker(pool, adapter_connections.discard)


@pytest.mark.asyncio
async def test_concurrent_adapter_uses_at_most_four_connections(monkeypatch):
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local test PostgreSQL")
    monkeypatch.setenv("PG_ADAPTER_REUSE_CONNECTIONS", "true")
    monkeypatch.setattr(adapter, "_DATABASE_URL", url)
    with ThreadPoolExecutor(max_workers=4) as pool:
        monkeypatch.setattr(adapter, "_SYNC_EXECUTOR", pool)
        rows = await asyncio.gather(*(
            asyncio.to_thread(Probe(None, "probe")._run_sync) for _ in range(16)
        ))
        assert 1 <= len({row["pid"] for row in rows}) <= 4
