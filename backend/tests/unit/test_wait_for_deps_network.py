"""Loopback proxies must be probed at the application protocol level."""
import asyncio
import os
from pathlib import Path
import runpy
from unittest.mock import AsyncMock

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "deploy/infra/wait-for-deps-net"


@pytest.mark.asyncio
async def test_both_protocols_are_required(monkeypatch, capsys):
    mod = runpy.run_path(str(SCRIPT))
    entry = mod["main"]
    monkeypatch.setenv("WAIT_SECONDS", "1")
    monkeypatch.setenv("DATABASE_URL", "postgresql://localhost/test")
    monkeypatch.setenv("REDIS_URL", "redis://localhost")
    checks = [AsyncMock(return_value=True), AsyncMock(return_value=True)]
    for name, check in zip(("postgres_ready", "redis_ready"), checks):
        monkeypatch.setitem(entry.__globals__, name, check)
    assert await entry() == 0
    checks[1].side_effect = RuntimeError("private-sample")
    assert await entry() == 1
    assert "private-sample" not in capsys.readouterr().err
    monkeypatch.delenv("DATABASE_URL")
    assert await entry() == 1


@pytest.mark.asyncio
async def test_accept_then_close_and_closed_port_both_fail():
    mod = runpy.run_path(str(SCRIPT))

    def drop(reader, writer):
        writer.close()

    server = await asyncio.start_server(drop, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        for listening in (True, False):
            if not listening:
                server.close()
                await server.wait_closed()
            for name, scheme in (("postgres_ready", "postgresql"), ("redis_ready", "redis")):
                url = f"{scheme}://127.0.0.1:{port}"
                assert not await mod["probe"](mod[name], url)
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_real_postgres_ready():
    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires local test PostgreSQL")
    assert await runpy.run_path(str(SCRIPT))["postgres_ready"](url)
