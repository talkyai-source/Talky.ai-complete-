"""
Health Check Endpoint — API v1 Scoped

Provides detailed health status for application-level monitoring.
The root-level /health (used by Docker) is defined in main.py.
This endpoint adds API-version-scoped health info at /api/v1/health.
"""
import asyncio

from fastapi import APIRouter, HTTPException, Request, Response, status
from datetime import datetime
from typing import Dict, Any

from app.core import readiness
from app.core.security.internal_auth import is_internal_service_request

router = APIRouter(tags=["health"])

# Per-dependency ping budget for the deep probe. Bounded so a wedged/
# blackholed DB or Redis can never hang the probe (and thus the LB's
# health decision) — a timeout is treated as "down", same as a hard error.
_DEEP_PING_TIMEOUT_S = 0.5


@router.get("/healthz/ready")
async def readiness_probe(response: Response) -> Dict[str, Any]:
    """
    Kubernetes-style readiness probe.

    Returns 200 when the pod is ready to take new calls, 503 when:
      - the pod is draining (graceful shutdown started), or
      - the pod is at capacity (active_sessions >= MAX_TELEPHONY_SESSIONS)

    The load balancer reads this to decide whether to route to this pod.
    """
    snap = readiness.snapshot()
    if not snap["ready"]:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        response.headers["Retry-After"] = str(
            readiness.retry_after_seconds_for_capacity()
        )
    return snap


@router.get("/healthz/live")
async def liveness_probe() -> Dict[str, Any]:
    """Kubernetes liveness — always 200 if the event loop is alive."""
    return {"alive": True, "ts": datetime.utcnow().isoformat() + "Z"}


@router.get("/healthz/deep")
async def deep_readiness_probe(response: Response, request: Request) -> Dict[str, Any]:
    """
    Deep readiness probe — actively pings the pod's hard dependencies.

    Unlike GET /healthz/ready (which only reports drain/capacity state and
    would happily return ready=true against a dead database), this probe
    issues a bounded SELECT 1 to Postgres and a PING to Redis so a pod with a
    dead dependency reports NOT ready and the load balancer stops routing to
    it. Point the LB at /healthz/ready for fast capacity gating and at
    /healthz/deep for dependency-aware readiness.

    Policy:
      - DB down / unreachable  → ready=false, HTTP 503 (there is NO fallback
        for Postgres; a pod that can't reach it cannot serve).
      - Redis down or disabled → reported as "down"/"disabled". In production
        ready=false, HTTP 503: the in-memory fallback queues jobs in one
        process and rate-limits per process (QA F2-16). Elsewhere ready stays
        true, since development degrades to that fallback by design.
      - Container not started   → ready=false, HTTP 503.

    Each ping is capped at ~500ms via asyncio.wait_for; a timeout is treated
    as "down". The handler never raises — any unexpected error degrades to a
    not-ready / down report so the probe itself can't take the pod down.
    Public callers receive readiness and alert configuration only; dependency
    details require the configured internal-service token.
    """
    from app.core.container import get_container

    response.headers["Cache-Control"] = "no-store"
    internal = is_internal_service_request(request)
    container = get_container()
    from app.core.operational_alerts import alerting_status

    result: Dict[str, Any] = {"ready": True, "db": "unknown", "redis": "unknown"}
    try:
        result["alerting"] = alerting_status()
    except Exception:
        result["alerting"] = "unavailable"

    if not container.is_initialized:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        result.update(ready=False, db="not_initialized", redis="not_initialized")
        return result if internal else {"ready": False, "alerting": result["alerting"]}

    # DB — fatal on failure (no fallback exists).
    try:
        await asyncio.wait_for(
            container.db_pool.fetchval("SELECT 1"), timeout=_DEEP_PING_TIMEOUT_S
        )
        result["db"] = "ok"
    except Exception:
        result["db"] = "down"
        result["ready"] = False

    # Redis — fatal in production (QA F2-16); elsewhere the in-memory fallback
    # makes a dead Redis degraded, not fatal.
    try:
        redis_client = container.redis
        if redis_client is None:
            result["redis"] = "disabled"
        else:
            await asyncio.wait_for(
                redis_client.ping(), timeout=_DEEP_PING_TIMEOUT_S
            )
            result["redis"] = "ok"
    except Exception:
        result["redis"] = "down"
    from app.core.container import redis_required

    if result["redis"] in {"disabled", "down"} and redis_required():
        result["ready"] = False

    if not result["ready"]:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return result if internal else {"ready": result["ready"], "alerting": result["alerting"]}


# Background-worker liveness registry: worker-name → the Redis key that worker
# refreshes on each heartbeat tick. Adding voice/reminder/cleanup workers later
# is one line each once they write their own heartbeat key (see
# DialerWorker.HEARTBEAT_REDIS_KEY). A worker is "healthy" when its heartbeat is
# fresher than _WORKER_STALE_AFTER_S.
_WORKER_HEARTBEAT_KEYS: Dict[str, str] = {
    "dialer": "dialer:heartbeat_ts",
    "voice": "voice:heartbeat_ts",
    "reminder": "reminder:heartbeat_ts",
}
_WORKER_STALE_AFTER_S = 180


async def read_worker_heartbeats(redis_client: Any, *, now: float | None = None) -> list[Dict[str, Any]]:
    """Read each configured worker heartbeat, retaining the legacy role-only shape by default."""
    import math
    import os
    import time
    observed = time.time() if now is None else now
    async def read(name: str, key: str) -> Dict[str, Any]:
        beat = None
        reason = "heartbeat_missing"
        try:
            if redis_client is None:
                raise RuntimeError("Redis unavailable")
            raw = await asyncio.wait_for(redis_client.get(key), timeout=_DEEP_PING_TIMEOUT_S)
            if raw is not None:
                if isinstance(raw, (bytes, bytearray)):
                    raw = raw.decode("utf-8")
                beat = float(raw)
                if not math.isfinite(beat) or beat <= 0:
                    beat = None
                    reason = "heartbeat_invalid"
                elif beat > observed:
                    reason = "heartbeat_in_future"
                    beat = None
                else:
                    reason = "recent_heartbeat" if observed - beat < _WORKER_STALE_AFTER_S else "heartbeat_stale"
        except (TypeError, ValueError, UnicodeError):
            reason = "heartbeat_invalid"
        except Exception:
            reason = "heartbeat_read_unavailable"
        age = observed - beat if beat is not None else None
        return {"name": name, "last_beat_epoch": beat, "age_seconds": age,
                "healthy": reason == "recent_heartbeat", "reason": reason}
    targets = []
    for name, location in _WORKER_HEARTBEAT_KEYS.items():
        nodes = os.getenv(f"TALKY_{name.upper()}_NODES", "")
        selected = list(dict.fromkeys(n.strip() for n in nodes.split(",") if n.strip()))
        targets.extend((name, location, node) for node in selected or [""])
    rows = await asyncio.gather(*(
        read(name, location + (":" + node if node else "")) for name, location, node in targets
    ))
    for row, (_, _, node) in zip(rows, targets):
        if node:
            row["node"] = node
    return list(rows)


@router.get("/healthz/watch")
async def healthwatch_probe(response: Response) -> Dict[str, Any]:
    """
    Public, coarse view of the server's own health watch, for the outside
    uptime watch: ``{"clear", "failing", "ran_recently"}``. ``clear`` is true
    only when the watch completed a run in the last ten minutes and holds no
    check as failing. Check names and values are never returned. The answer is
    always HTTP 200: the caller judges ``clear``, and a dead API is already
    covered by its own checks.
    """
    from app.core.container import get_container
    from app.core.operational_alerts import healthwatch_public_state

    response.headers["Cache-Control"] = "no-store"
    container = get_container()
    redis_client = (
        getattr(container, "redis", None) if container.is_initialized else None
    )
    return await healthwatch_public_state(redis_client)


@router.get("/healthz/workers")
async def workers_health_probe(response: Response, request: Request) -> Dict[str, Any]:
    """
    Public background-worker liveness signal. Per-worker details require the
    configured internal-service token; monitoring needs only the aggregate.

    Reads each registered worker's Redis heartbeat timestamp and reports
    per-worker ``{name, last_beat_epoch, age_seconds, healthy}`` where healthy
    means the heartbeat is younger than _WORKER_STALE_AFTER_S. Overall HTTP 200
    only when EVERY known worker is healthy; 503 if any is stale or missing
    (worker dead, hung, or Redis unreachable) so an alert fires.

    Each Redis read is bounded so a wedged Redis can't hang the probe — a
    timeout/error is treated as "no heartbeat" → that worker is unhealthy.
    """
    import time as _time
    from app.core.container import get_container

    response.headers["Cache-Control"] = "no-store"
    container = get_container()
    redis_client = (
        getattr(container, "redis", None) if container.is_initialized else None
    )

    workers = await read_worker_heartbeats(redis_client, now=_time.time())
    all_healthy = all(worker["healthy"] for worker in workers)

    result: Dict[str, Any] = {"healthy": all_healthy, "workers": workers}
    if not all_healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return result if is_internal_service_request(request) else {"healthy": all_healthy}


@router.get("/health", status_code=status.HTTP_200_OK)
async def health_check() -> Dict[str, Any]:
    """
    Basic API-scoped health check.

    Frontend and monitoring probes expect this route at /api/v1/health.
    """
    return {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "service": "talky-backend",
    }


@router.get("/health/detailed", status_code=status.HTTP_200_OK)
async def detailed_health_check(request: Request, response: Response) -> Dict[str, Any]:
    """
    Detailed health check for application monitoring.

    Includes container, Redis, and session status for internal callers only.
    Docker uses the simpler GET /health in main.py.
    """
    if not is_internal_service_request(request):
        raise HTTPException(status_code=401, detail="Internal-service authentication required")
    response.headers["Cache-Control"] = "no-store"
    from app.core.container import get_container

    health: Dict[str, Any] = {
        "status": "healthy",
        "timestamp": datetime.utcnow().isoformat() + "Z",
        "service": "talky-backend",
    }

    container = get_container()
    if container.is_initialized:
        health["container"] = "initialized"
        health["redis_enabled"] = container.redis_enabled
        if container._session_manager:
            health["active_sessions"] = (
                container.session_manager.get_active_session_count()
            )
    else:
        health["container"] = "not_initialized"

    return health
