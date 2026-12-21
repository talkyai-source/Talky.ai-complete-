"""Production requirements shared by the application pair. Never log values."""
from __future__ import annotations

import os
from urllib.parse import unquote, urlsplit

from app.core.prod_gate import GateViolation, ProductionGateError
from app.core.telephony_standby import (
    OWNERSHIP_STRICT_SETTING,
    RETRY_FOREVER_SETTING,
    ownership_strict_enabled,
    retry_forever_enabled,
)


def _enabled() -> bool:
    return os.getenv("TALKY_MULTI_SERVER", "").strip().lower() in {"1", "true", "yes", "on"}


def _protected_redis(name: str) -> bool:
    value = os.getenv(name, "")
    if any(ch.isspace() for ch in value):
        return False
    try:
        parsed = urlsplit(value)
        return bool(
            parsed.scheme in {"redis", "rediss"}
            and parsed.hostname
            and parsed.port != 0
            and unquote(parsed.password or "").strip()
        )
    except ValueError:
        return False


def multi_server_violations() -> list[GateViolation]:
    """Called inside the existing production-only gate."""
    if not _enabled():
        if retry_forever_enabled() and (
            not ownership_strict_enabled()
            or os.getenv("TELEPHONY_STATE_BACKEND", "").strip().lower() != "redis"
        ):
            return [GateViolation("multi_server", "Persistent standby requires strict Redis ownership")]
        return []
    from app.core.call_route_owner_gate import GATE_SETTING, gate_enabled

    from app.core.database_policy import restricted_role_required, tls_required

    try:
        pool_has_room = int(os.getenv("PG_POOL_MAX_SIZE", "20")) >= 2
    except ValueError:
        pool_has_room = False
    checks = [
        (pool_has_room, "PG_POOL_MAX_SIZE of at least two for the phone control session"),
        (tls_required(), "DATABASE_TLS_REQUIRED=true"),
        (restricted_role_required(), "DATABASE_REQUIRE_RESTRICTED_ROLE=true"),
        (os.getenv("TELEPHONY_STATE_BACKEND", "").strip().lower() == "redis",
         "TELEPHONY_STATE_BACKEND=redis"),
        (ownership_strict_enabled(), OWNERSHIP_STRICT_SETTING + "=true"),
        (retry_forever_enabled(), RETRY_FOREVER_SETTING + "=true"),
        (gate_enabled(), GATE_SETTING + "=true"),
        (bool(os.getenv("POD_ID", "").strip()), "a distinct POD_ID"),
        (_protected_redis("REDIS_URL"), "REDIS_URL with a Redis host and password"),
        (_protected_redis("RATE_LIMIT_STORAGE_URI"),
         "RATE_LIMIT_STORAGE_URI with a Redis host and password"),
        (os.getenv("NUMBER_REQUEST_DOCUMENTS_BACKEND", "").strip().lower() == "s3",
         "NUMBER_REQUEST_DOCUMENTS_BACKEND=s3"),
        (all(os.getenv(name, "").strip() for name in (
            "S3_ACCESS_KEY_ID",
            "S3_SECRET_ACCESS_KEY",
            "S3_BUCKET_NAME",
        )) and os.getenv("S3_BUCKET_NAME", "").strip().lower() != "local",
         "shared S3 bucket and access settings"),
    ]
    return [
        GateViolation("multi_server", f"Multiple servers require {requirement}")
        for valid, requirement in checks if not valid
    ]


def validate_multi_server_backend(environment: str, backend: object) -> None:
    """Reject the state factory's local fallback before it can claim ownership."""
    if environment != "production" or not (_enabled() or retry_forever_enabled()):
        return
    from app.domain.services.telephony.state_backend import RedisBackedStateBackend

    if not isinstance(backend, RedisBackedStateBackend):
        raise ProductionGateError("Multiple servers require a live Redis state backend")
