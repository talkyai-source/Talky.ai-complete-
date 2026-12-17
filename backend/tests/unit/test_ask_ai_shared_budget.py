"""Two API replicas must debit one rolling budget."""
import asyncio
from unittest.mock import AsyncMock

import fakeredis
import fakeredis.aioredis
import pytest

from app.domain.services.shared_start_budget import reserve_start


@pytest.mark.asyncio
async def test_concurrent_visitors_cannot_overspend_site_limit():
    server = fakeredis.FakeServer()
    clients = [fakeredis.aioredis.FakeRedis(server=server) for _ in range(2)]
    try:
        results = await asyncio.gather(*(
            reserve_start(clients[i % 2], f"192.0.2.{i}", 7, 3, 2) for i in range(30)
        ))
        assert results.count(None) == 7
        assert results.count("site_daily") == 23
        assert await clients[0].zcard("demo:{starts}:all") == 7
        assert await clients[0].dbsize() == 8
    finally:
        for client in clients:
            await client.aclose()


@pytest.mark.asyncio
async def test_rolling_windows_and_expiry():
    async with fakeredis.aioredis.FakeRedis() as client:
        async def start():
            return await reserve_start(client, "192.0.2.5", 10, 2, 1)

        assert await start() is None
        assert await start() == "visitor_hourly"
        names = await client.keys("demo:*")
        assert len(names) == 2
        for name in names:
            assert b"192.0.2.5" not in name
            assert 0 < await client.ttl(name) <= 86401
            member, score = (await client.zrange(name, 0, 0, withscores=True))[0]
            await client.zadd(name, {member: score - 3600_000_000})
        assert await start() is None
        assert await start() == "visitor_daily"
        for name in names:
            for member in await client.zrange(name, 0, -1):
                await client.zadd(name, {member: 1})
        assert await start() is None
        assert await client.zcard("demo:{starts}:all") == 1


@pytest.mark.asyncio
async def test_failure_does_not_grant_a_local_start():
    client = AsyncMock()
    client.eval.side_effect = ConnectionError
    assert await reserve_start(client, "192.0.2.1", 10, 3, 1) == "unavailable"
    assert await reserve_start(None, "192.0.2.1", 10, 3, 1) == "unavailable"
