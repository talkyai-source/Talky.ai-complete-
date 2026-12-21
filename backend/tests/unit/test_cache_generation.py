"""A different process can invalidate an unexpired local cache."""
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fakeredis.aioredis import FakeRedis
import pytest

from app.core import container
from app.core.cache_generation import changing, generation
from app.core.security.webhook_verification import WebhookSecretManager
from app.domain.services.credential_resolver import CredentialResolver


@pytest.mark.asyncio
async def test_versions_are_scoped_and_eviction_cannot_revive_old_values(monkeypatch):
    async with FakeRedis() as redis:
        monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=redis))
        tenant = str(uuid4())
        first = await generation(tenant)
        assert first and first == await generation(tenant.upper())
        other = await generation("other")
        hook = await generation(tenant, "orders")
        async with changing(tenant):
            assert await generation(tenant) is None
        assert await generation(tenant) != first
        assert await generation("other") == other
        assert await generation(tenant, "orders") == hook
        await redis.flushdb()
        assert await generation(tenant, "orders") != hook


@pytest.mark.asyncio
async def test_rotation_visible_without_waiting_for_ttl(monkeypatch):
    async with FakeRedis(decode_responses=True) as redis:
        monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=redis))
        tenant = str(uuid4())
        resolver = CredentialResolver(db_pool=object())
        lookup = AsyncMock(side_effect=[("found", "old"), ("found", "new")])
        monkeypatch.setattr(resolver, "_resolve_tenant", lookup)
        try:
            assert await resolver.resolve("groq", tenant_id=tenant) == "old"
            assert await resolver.resolve("groq", tenant_id=tenant) == "old"
            async with changing(tenant):
                assert await generation(tenant) is None
            assert await resolver.resolve("groq", tenant_id=tenant) == "new"
            assert lookup.await_count == 2
        finally:
            CredentialResolver.invalidate_cache(tenant_id=tenant)


@pytest.mark.asyncio
async def test_changed_or_unavailable_webhook_generation_bypasses_cache(monkeypatch):
    async with FakeRedis() as redis:
        monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=redis))
        manager = WebhookSecretManager()
        tenant = str(uuid4())
        for failure in (False, True):
            stamp = await generation(tenant, "orders")
            manager._cache[f"{tenant}:orders"] = ("old", 1e12, stamp)
            assert await manager.get_secret(tenant, "orders") == "old"
            if failure:
                monkeypatch.setattr(redis, "get", AsyncMock(side_effect=ConnectionError))
            else:
                async with changing(tenant, "orders"):
                    assert await generation(tenant, "orders") is None
            assert await manager.get_secret(tenant, "orders") is None


@pytest.mark.asyncio
async def test_overlapping_writes_keep_readers_off_the_cache(monkeypatch):
    async with FakeRedis() as redis:
        monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=redis))
        tenant = str(uuid4())
        first = await generation(tenant)
        async with changing(tenant):
            async with changing(tenant):
                assert await generation(tenant) is None
            assert await generation(tenant) is None
        assert await generation(tenant) not in (None, first)


@pytest.mark.asyncio
async def test_publication_failure_cannot_restore_stale_webhook(monkeypatch):
    async with FakeRedis() as redis:
        monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=redis))
        tenant = str(uuid4())
        previous = await generation(tenant, "orders")
        async with changing(tenant, "orders"):
            monkeypatch.setattr(redis, "eval", AsyncMock(side_effect=ConnectionError))
        assert await generation(tenant, "orders") is None
        assert previous
        # Expiry must create a fresh generation, never the previous one.
        await redis.flushdb()
        assert await generation(tenant, "orders") not in (previous, None)


@pytest.mark.asyncio
async def test_missing_coordinator_stops_multi_server_writes_only(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setattr(container, "get_container", lambda: SimpleNamespace(redis=None))
    monkeypatch.setenv("TALKY_MULTI_SERVER", "yes")
    assert await generation("tenant") is None
    with pytest.raises(HTTPException) as caught:
        async with changing("tenant"):
            pytest.fail("database write would have started")
    assert caught.value.status_code == 503
    monkeypatch.delenv("TALKY_MULTI_SERVER")
    async with changing("tenant"):
        assert await generation("tenant") == "local"
