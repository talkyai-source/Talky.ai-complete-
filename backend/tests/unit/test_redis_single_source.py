"""Explicit URLs win, then environment components, then legacy configuration."""
from urllib.parse import unquote, urlsplit
from uuid import uuid4

from app.core.container import redis_connection_url


def test_components_and_legacy_fallback(monkeypatch):
    for name in ("REDIS_URL", "REDIS_HOST", "REDIS_PORT", "REDIS_PASSWORD", "REDIS_DB"):
        monkeypatch.delenv(name, raising=False)
    config = {"redis_url": "redis://localhost:6380/1"}
    assert redis_connection_url(config) == config["redis_url"]
    value = uuid4().hex + "/@#"
    monkeypatch.setenv("REDIS_PASSWORD", value)
    monkeypatch.setenv("REDIS_HOST", "10.10.1.33")
    assert redis_connection_url(config) == redis_connection_url()
    parsed = urlsplit(redis_connection_url())
    assert parsed.hostname == "10.10.1.33"
    assert unquote(parsed.password) == value
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6381/2")
    assert redis_connection_url(config) == "redis://localhost:6381/2"
