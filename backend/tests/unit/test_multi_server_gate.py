"""Exercise configuration and actual backend independently, without live services."""
from pathlib import Path

import pytest

from app.core.multi_server_gate import multi_server_violations, validate_multi_server_backend
from app.core.prod_gate import ProductionGateError, enforce_production_gate
from app.domain.services.telephony.state_backend import RedisBackedStateBackend


@pytest.fixture
def pair(monkeypatch):
    host = "redis://:x@localhost:6379/0"
    values = {
        "TALKY_MULTI_SERVER": "true",
        "DATABASE_TLS_REQUIRED": "true",
        "DATABASE_REQUIRE_RESTRICTED_ROLE": "true",
        "TELEPHONY_STATE_BACKEND": "redis",
        "TELEPHONY_OWNERSHIP_STRICT": "yes",
        "TELEPHONY_STANDBY_RETRY_FOREVER": "1",
        "TELEPHONY_STANDBY_CALL_ROUTE_GATE": "on",
        "POD_ID": "app1",
        "REDIS_URL": host,
        "RATE_LIMIT_STORAGE_URI": host,
        "NUMBER_REQUEST_DOCUMENTS_BACKEND": "s3",
        "S3_ACCESS_KEY_ID": "x",
        "S3_SECRET_ACCESS_KEY": "x",
        "S3_BUCKET_NAME": "media",
    }
    for name, value in values.items():
        monkeypatch.setenv(name, value)
    return values


def test_pair_needs_every_setting(pair, monkeypatch):
    assert multi_server_violations() == []
    for name in pair:
        if name == "TALKY_MULTI_SERVER":
            continue
        with monkeypatch.context() as scoped:
            scoped.delenv(name)
            assert len(multi_server_violations()) == 1, name


@pytest.mark.parametrize("name,value", [
    ("TELEPHONY_STATE_BACKEND", "memory"),
    ("TELEPHONY_OWNERSHIP_STRICT", "off"),
    ("TELEPHONY_STANDBY_RETRY_FOREVER", "false"),
    ("TELEPHONY_STANDBY_CALL_ROUTE_GATE", "0"),
    ("POD_ID", "   "),
    ("PG_POOL_MAX_SIZE", "1"),
    ("PG_POOL_MAX_SIZE", "bad"),
    ("S3_BUCKET_NAME", "local"),
    ("RATE_LIMIT_STORAGE_URI", "memory://"),
    ("RATE_LIMIT_STORAGE_URI", "redis://localhost/1"),
    ("REDIS_URL", "redis://:x@localhost:99999"),
    ("REDIS_URL", "redis://user@localhost"),
    ("REDIS_URL", "redis://:%20@localhost"),
    ("REDIS_URL", "redis://:x@[bad"),
    ("NUMBER_REQUEST_DOCUMENTS_BACKEND", "local"),
])
def test_invalid_pair_settings(pair, monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    assert [v.rule for v in multi_server_violations()] == ["multi_server"]


def test_production_gate_includes_pair_rules_without_values(pair, monkeypatch, caplog):
    monkeypatch.setenv("ENVIRONMENT", "production")
    monkeypatch.setenv("REDIS_URL", "invalid://:private-sample@localhost")
    with pytest.raises(ProductionGateError) as exc:
        enforce_production_gate()
    report = str(exc.value) + caplog.text
    assert "multi_server" in report
    assert "private-sample" not in report


def test_actual_fallback_refused_before_any_owner_claim(pair):
    with pytest.raises(ProductionGateError):
        validate_multi_server_backend("production", object())
    validate_multi_server_backend("production", object.__new__(RedisBackedStateBackend))
    validate_multi_server_backend("development", object())
    code = (Path(__file__).resolve().parents[2] / "app/main.py").read_text(encoding="utf-8")
    assert code.index("_state_backend = get_state_backend()") < code.index(
        "validate_multi_server_backend(environment, _state_backend)"
    ) < code.index("await _state_backend.acquire_telephony_ownership_strict()")


def test_default_remains_single_server(monkeypatch):
    monkeypatch.delenv("TALKY_MULTI_SERVER", raising=False)
    monkeypatch.setenv("TELEPHONY_STATE_BACKEND", "memory")
    assert not multi_server_violations()
    validate_multi_server_backend("production", object())


def test_persistent_standby_cannot_use_fail_open_ownership_without_pair_flag(monkeypatch):
    monkeypatch.delenv("TALKY_MULTI_SERVER", raising=False)
    monkeypatch.setenv("TELEPHONY_STANDBY_RETRY_FOREVER", "true")
    monkeypatch.setenv("TELEPHONY_OWNERSHIP_STRICT", "off")
    monkeypatch.setenv("TELEPHONY_STATE_BACKEND", "redis")
    assert len(multi_server_violations()) == 1
    monkeypatch.setenv("TELEPHONY_OWNERSHIP_STRICT", "true")
    assert not multi_server_violations()
    with pytest.raises(ProductionGateError):
        validate_multi_server_backend("production", object())
    monkeypatch.setenv("TELEPHONY_STATE_BACKEND", "memory")
    assert multi_server_violations()
