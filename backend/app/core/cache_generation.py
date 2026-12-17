"""Invalidate local cached results across processes without publishing their contents."""
from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from hashlib import sha256
import logging
import os
from uuid import UUID, uuid4

logger = logging.getLogger(__name__)

# Keep the read path to one GET. A failed post-commit update leaves a
# bounded bypass marker, never the generation used before the change.
# Count overlapping writers so one completion cannot reopen the cache.
_CHANGE = """
local prior = redis.call('GET', KEYS[1]) or ''
local writers = tonumber(string.match(prior, '^changing:(%d+)$')) or 0
writers = writers + tonumber(ARGV[1])
if writers > 0 then
    redis.call('SET', KEYS[1], 'changing:' .. writers, 'EX', 600)
else
    redis.call('SET', KEYS[1], ARGV[2], 'EX', 86400)
end
return 1
"""


def _shared_required():
    return os.getenv("TALKY_MULTI_SERVER", "").strip().lower() in {"true", "yes", "on", "1"}


def _scope(tenant_id: str, webhook: str | None) -> str:
    try:
        tenant_id = str(UUID(str(tenant_id)))
    except ValueError:
        tenant_id = str(tenant_id)
    kind = "ai" if webhook is None else "hook:" + webhook
    return "cache-generation:" + sha256(f"{tenant_id}\0{kind}".encode()).hexdigest()


@asynccontextmanager
async def changing(tenant_id: str, webhook: str | None = None):
    """Place the marker before a write and publish the new version after commit."""
    from app.core.container import get_container

    scope = _scope(tenant_id, webhook)
    client = get_container().redis
    marked = False
    try:
        if client is not None:
            async with asyncio.timeout(0.5):
                marked = bool(await client.eval(_CHANGE, 1, scope, 1, ""))
    except Exception as exc:
        logger.warning("Shared cache write barrier unavailable error=%s", type(exc).__name__)
    if not marked and _shared_required():
        from fastapi import HTTPException

        raise HTTPException(503, detail="Cannot coordinate this change. Please retry.")
    try:
        yield
    finally:
        if client is not None:
            try:
                async with asyncio.timeout(0.5):
                    await client.eval(_CHANGE, 1, scope, -1 if marked else 0, uuid4().hex)
            except Exception as exc:
                logger.warning("Shared cache publication unavailable error=%s", type(exc).__name__)


async def generation(tenant_id: str, webhook: str | None = None) -> str | None:
    """A missing version is given a fresh ID, including after eviction.

    None means bypass the local cache. Redis-free development uses the
    original in-process cache. Redis operations are bounded on the call path.
    """
    from app.core.container import get_container

    try:
        client = get_container().redis
        if client is None:
            if _shared_required():
                return None
            return "local"
        scope = _scope(tenant_id, webhook)
        async with asyncio.timeout(0.5):
            current = await client.get(scope)
            if current:
                value = current.decode() if isinstance(current, bytes) else str(current)
                return None if value.startswith("changing:") else value
            version = uuid4().hex
            if await client.set(scope, version, ex=86400, nx=True):
                return version
            # A concurrent initializer won. Bypass once instead of using a
            # version which never became visible to the other processes.
            return None
    except Exception as exc:
        logger.warning("Shared cache generation unavailable error=%s", type(exc).__name__)
        return None
