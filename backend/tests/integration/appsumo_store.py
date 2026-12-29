"""Optional loopback-only verification in addition to the in-memory reservation tests."""
import os
import re
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from uuid import UUID

from fakeredis.aioredis import FakeRedis
from redis.asyncio import Redis

STORES = ["memory", "standalone"] if os.environ.get("TEST_DEAL_REDIS_URL") else ["memory"]


def _standalone():
    address = urlsplit(os.environ["TEST_DEAL_REDIS_URL"])
    if (address.scheme != "redis" or address.hostname not in {"127.0.0.1", "::1"}
            or address.username is not None or address.password is not None
            or address.query or address.fragment or not address.port
            or not re.fullmatch("/[1-9][0-9]?", address.path)):
        raise RuntimeError("Only a dedicated loopback test store and numbered database are accepted")
    return Redis(host=address.hostname, port=address.port, db=int(address.path[1:]),
                 socket_timeout=3, socket_connect_timeout=2)


@asynccontextmanager
async def meter_store(mode, *tenants):
    keys = []
    for tenant in tenants:
        pending = f"minutes:pending:{UUID(str(tenant))}"
        keys.extend([pending, "minutes:weights:{" + pending + "}"])
    async with (_standalone() if mode == "standalone" else FakeRedis()) as store:
        if await store.exists(*keys):
            raise RuntimeError("Expected unused reservation keys")
        try:
            yield store
        finally:
            await store.delete(*keys)
