"""Prove shared counters and transient OAuth failures without external services."""
from unittest.mock import AsyncMock, Mock

from fastapi import HTTPException
from limits import RateLimitItemPerMinute
from limits.storage import MemoryStorage
import pytest
import redis.asyncio

from app.api.v1.endpoints import secrets as validation
from app.api.v1.endpoints.auth import _shared
from app.infrastructure.connectors.oauth import OAuthStateError, OAuthStateManager


def test_limiter_defaults_to_local_storage(monkeypatch):
    monkeypatch.delenv("RATE_LIMIT_STORAGE_URI", raising=False)
    assert isinstance(_shared._build_limiter().limiter.storage, MemoryStorage)


def test_redis_is_bounded_and_no_local_fallback(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_STORAGE_URI", "redis://localhost:6379/2")
    instance = _shared._build_limiter()
    opts = instance.limiter.storage.storage.connection_pool.connection_kwargs
    assert opts["db"] == 2
    assert 0 < opts["socket_timeout"] < 1
    assert 0 < opts["socket_connect_timeout"] < 1
    assert not instance._in_memory_fallback_enabled


def test_two_processes_share_the_same_window(monkeypatch):
    monkeypatch.delenv("RATE_LIMIT_STORAGE_URI", raising=False)
    first, second = _shared._build_limiter(), _shared._build_limiter()
    second.limiter.storage = first.limiter.storage
    monkeypatch.setenv("RATE_LIMIT_STORAGE_URI", "redis://localhost")
    ip = "192.0.2.8"
    login = RateLimitItemPerMinute(1)
    assert first.limiter.hit(login, "login", ip)
    assert not second.limiter.hit(login, "login", ip)
    for i in range(30):
        monkeypatch.setattr(_shared, "limiter", (first, second)[i % 2])
        assert not validation._validate_rate_limited(ip)
    monkeypatch.setattr(_shared, "limiter", first)
    assert validation._validate_rate_limited(ip)
    assert not validation._validate_rate_limited("192.0.2.9")


def test_counter_failure_cannot_open_a_fresh_local_window(monkeypatch):
    monkeypatch.setenv("RATE_LIMIT_STORAGE_URI", "redis://localhost")
    monkeypatch.setattr(_shared.limiter.limiter.storage, "acquire_entry",
                        Mock(side_effect=ConnectionError))
    with pytest.raises(HTTPException) as error:
        validation._validate_rate_limited("192.0.2.10")
    assert error.value.status_code == 503


@pytest.mark.asyncio
async def test_failed_ping_recovers_on_next_request(monkeypatch):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("TALKY_MULTI_SERVER", "true")
    failed, recovered = AsyncMock(), AsyncMock()
    failed.ping.side_effect = ConnectionError("private-sample")
    monkeypatch.setattr(redis.asyncio, "from_url", Mock(side_effect=[failed, recovered]))
    manager = OAuthStateManager()
    with pytest.raises(OAuthStateError, match="unavailable"):
        await manager._get_redis()
    failed.aclose.assert_awaited_once()
    assert not manager._use_memory
    assert await manager._get_redis() is recovered
    recovered.ping.assert_awaited_once()


@pytest.mark.asyncio
async def test_single_server_keeps_local_fallback(monkeypatch):
    monkeypatch.delenv("TALKY_MULTI_SERVER", raising=False)
    monkeypatch.setattr(redis.asyncio, "from_url", Mock(side_effect=ConnectionError))
    manager = OAuthStateManager()
    assert await manager._get_redis() is None
    assert manager._use_memory
