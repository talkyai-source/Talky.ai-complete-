"""The owner probe and the standby call-route gate (two application servers).

With two application servers only one call process holds the phone lock: the
phone owner. ``GET /api/v1/healthz/owner`` answers 200 in that process and 503
everywhere else; a local HAProxy on each application server polls it to send
call routes to the owner, so it reads two in-process flags and nothing else.

With ``TELEPHONY_STANDBY_CALL_ROUTE_GATE`` set, a call process that is not the
owner answers every call route (the routes nginx sends to the call process)
with 503 ``telephony_not_active_on_node`` before any handler, dependency or
database work. With the setting unset nothing changes.

No lifespan, no Redis server, no database and no network run here: the state
backend is a stub or sits on a fakeredis server, and the full-stack tests use
the real routers behind the real middleware with synthetic ports.
"""
from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi import Depends, FastAPI, Request, WebSocket
from starlette.testclient import TestClient, WebSocketDenialResponse

from tests.unit.test_operational_endpoint_exposure import mounted  # noqa: F401

BACKEND = Path(__file__).resolve().parents[2]
NGINX = BACKEND / "deploy" / "infra" / "nginx" / "api.talkleeai.com.conf"
GATE = "TELEPHONY_STANDBY_CALL_ROUTE_GATE"
PROBE = "/api/v1/healthz/owner"
CODE = "telephony_not_active_on_node"
OWNER_LOCK = "telephony:ari_owner"
CALL_ID = "11111111-2222-4333-8444-555555555555"
PROBE_FIELDS = {"owner", "telephony_enabled", "call_control_connected"}

# At least one request for every call-route rule except the health one.
CALL_SAMPLES = [
    ("POST", "/api/v1/sip/telephony/call"),
    ("POST", "/api/v1/sip/telephony/hangup/abc"),
    ("GET", "/api/v1/sip/telephony/status"),
    ("POST", "/api/v1/sip/telephony/audio/7f3a"),
    ("POST", "/api/v1/twilio/answer"),
    ("POST", "/api/v1/vonage/event"),
    ("POST", "/api/v1/calls/1234/hangup"),
    ("POST", "/api/v1/calls/1234/hangup/"),
    ("GET", "/api/v1/admin/inbound/controls"),
    ("PUT", "/api/v1/admin/inbound/controls/"),
    ("POST", "/api/v1/admin/calls/1234/terminate"),
    ("POST", "/api/v1/campaigns/c1/pause"),
    ("POST", "/api/v1/campaigns/c1/stop/"),
    ("POST", "/api/v1/admin/campaigns/c1/pause"),
    ("POST", "/api/v1/admin/campaigns/c1/stop/"),
    ("DELETE", "/api/v1/campaigns/c1"),
]
# Same leading text as a call route, another segment, method or version.
LOOKALIKES = [
    ("POST", "/api/v1/sipx/telephony/call"),
    ("GET", "/api/v1/sip"),
    ("POST", "/api/v1/twilio-legacy/answer"),
    ("GET", "/api/v1/vonagex/ws-audio/u1"),
    ("POST", "/api/v1/calls/1234/hangup-summary"),
    ("GET", "/api/v1/calls/1234/hangup"),
    ("POST", "/api/v1/calls/1234/5678/hangup"),
    ("POST", "/api/v1/admin/inbound/controls-history"),
    ("POST", "/api/v1/admin/calls/1234/terminate/now"),
    ("POST", "/api/v1/campaigns/c1/pauses"),
    ("POST", "/api/v1/campaigns/c1/start"),
    ("GET", "/api/v1/admin/campaigns/c1/pause"),
    ("GET", "/api/v1/campaigns/c1"),
    ("DELETE", "/api/v1/campaigns/c1/contacts/x"),
    ("POST", "/api/v2/campaigns/c1/pause"),
    ("POST", "/prefix/api/v1/campaigns/c1/pause"),
]
# Health checks (two of them are call routes) and the probe itself.
EXEMPT_HTTP = [
    ("GET", "/api/v1/healthz/ready"),
    ("HEAD", "/api/v1/healthz/ready"),
    ("GET", "/api/v1/healthz/deep"),
    ("GET", PROBE),
]


# ── helpers ─────────────────────────────────────────────────────────────


class _FlagOnlyBackend:
    """Answers the two in-process ownership flags; anything else fails the test."""

    def __init__(self, *, owner: bool, decided: bool = True):
        self.owner = owner
        self.decided = decided
        self.reads: list[str] = []

    def is_telephony_owner(self) -> bool:
        self.reads.append("is_telephony_owner")
        return self.owner

    def telephony_ownership_decided(self) -> bool:
        self.reads.append("telephony_ownership_decided")
        return self.decided

    def __getattr__(self, name):
        raise AssertionError(f"the owner check touched {name!r}; only the two in-process flags may be read")


def _use_backend(monkeypatch, backend) -> None:
    from app.domain.services.telephony import state_backend

    monkeypatch.setattr(state_backend, "_STATE_BACKEND", backend)


def _settings(monkeypatch, *, gate, telephony: bool = True) -> None:
    if gate is None:
        monkeypatch.delenv(GATE, raising=False)
    else:
        monkeypatch.setenv(GATE, gate)
    if telephony:
        monkeypatch.delenv("TELEPHONY_ENABLED", raising=False)
    else:
        monkeypatch.setenv("TELEPHONY_ENABLED", "false")


async def _send(app, method: str, path: str, *, client_host: str = "203.0.113.20", headers=None):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False, client=(client_host, 43111))
    async with httpx.AsyncClient(transport=transport, base_url="https://api.synthetic.example") as client:
        return await client.request(method, path, headers=headers or {})


def _probe_app() -> FastAPI:
    from app.api.v1.endpoints.health_owner import router

    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    return app


def _gate_app():
    """Every path and method reaches one handler behind a recording dependency."""
    from app.core.call_route_owner_gate import StandbyCallRouteGate

    seen: list[tuple[str, str, str]] = []
    app = FastAPI()

    async def record(request: Request) -> None:
        seen.append(("dependency", request.method, request.url.path))

    @app.api_route("/{rest:path}", methods=["GET", "HEAD", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
                   dependencies=[Depends(record)])
    async def anything(request: Request):
        seen.append(("handler", request.method, request.url.path))
        return {"reached": True}

    @app.websocket("/{rest:path}")
    async def socket(websocket: WebSocket, rest: str):
        seen.append(("socket", "GET", websocket.url.path))
        await websocket.accept()
        await websocket.send_text("reached")
        await websocket.close()

    app.add_middleware(StandbyCallRouteGate)
    return app, seen


def _assert_refused(response) -> None:
    from app.workers.retry_policy import parse_bridge_error

    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == CODE
    assert response.headers["retry-after"] == "2"
    # The dialer reads this body as "telephony unavailable on this node".
    assert parse_bridge_error(response.text)[0] == CODE


def _nginx_rules() -> list[tuple[str, str]]:
    text = NGINX.read_text(encoding="utf-8")
    block = text[text.index('map "$request_method:$uri" $talky_upstream {'):]
    block = block[: block.index("}")]
    rules = [(m.group(1), m.group(2)) for m in re.finditer(r'^\s*"~([^"]+)"\s+(\w+);', block, re.M)]
    # A rule in another syntax would be skipped by the parser: fail instead.
    assert len([r for r in rules if r[1] == "talky_call"]) == block.count("talky_call;")
    return rules


def _nginx_upstream(method: str, path: str) -> str:
    for rule, upstream in _nginx_rules():
        if re.search(rule, f"{method}:{path}"):
            return upstream
    return "talky_web"


async def _wait_until(predicate, timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return bool(predicate())


# ── the owner probe ─────────────────────────────────────────────────────


async def test_probe_answers_200_in_the_call_process_that_owns_the_phones(monkeypatch):
    _settings(monkeypatch, gate=None)
    backend = _FlagOnlyBackend(owner=True)
    _use_backend(monkeypatch, backend)
    monkeypatch.setattr("app.domain.services.telephony.adapter_registry.get_adapter", lambda: None)
    response = await _send(_probe_app(), "GET", PROBE)
    assert response.status_code == 200, response.text
    assert response.json() == {"owner": True, "telephony_enabled": True, "call_control_connected": False}
    assert response.headers["cache-control"] == "no-store"
    assert set(backend.reads) <= {"is_telephony_owner", "telephony_ownership_decided"}


async def test_probe_answers_503_in_a_standby_call_process(monkeypatch):
    _settings(monkeypatch, gate=None)
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=False))
    response = await _send(_probe_app(), "GET", PROBE)
    assert response.status_code == 503, response.text
    assert response.json()["owner"] is False and response.json()["telephony_enabled"] is True
    assert set(response.json()) == PROBE_FIELDS


async def test_probe_answers_503_while_ownership_is_undecided(monkeypatch):
    # A Redis backend's flag starts True before the first claim answers.
    _settings(monkeypatch, gate=None)
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=True, decided=False))
    response = await _send(_probe_app(), "GET", PROBE)
    assert response.status_code == 503 and response.json()["owner"] is False


async def test_probe_answers_503_in_the_dashboard_process_without_reading_the_backend(monkeypatch):
    _settings(monkeypatch, gate=None, telephony=False)
    backend = _FlagOnlyBackend(owner=True)  # the memory backend always says owner
    _use_backend(monkeypatch, backend)
    response = await _send(_probe_app(), "GET", PROBE)
    assert response.status_code == 503, response.text
    assert response.json()["owner"] is False and response.json()["telephony_enabled"] is False
    assert backend.reads == []


async def test_probe_answers_200_on_todays_single_server_with_nothing_set(monkeypatch):
    from app.domain.services.telephony.state_backend import LocalOnlyStateBackend

    _settings(monkeypatch, gate=None)
    monkeypatch.delenv("TELEPHONY_STATE_BACKEND", raising=False)
    _use_backend(monkeypatch, LocalOnlyStateBackend())
    response = await _send(_probe_app(), "GET", PROBE, client_host="127.0.0.1")
    assert response.status_code == 200 and response.json()["owner"] is True


async def test_probe_answers_503_after_the_process_loses_the_lock(monkeypatch):
    from fakeredis import FakeServer
    from fakeredis.aioredis import FakeRedis

    from app.domain.services.telephony import adapter_registry
    from app.domain.services.telephony.session_registry import SessionRegistry
    from app.domain.services.telephony.state_backend import RedisBackedStateBackend

    _settings(monkeypatch, gate=None)
    monkeypatch.setattr(adapter_registry, "get_adapter", lambda: None)
    server = FakeServer()
    backend = RedisBackedStateBackend(SessionRegistry(FakeRedis(server=server), "host:proc"))
    backend._HEARTBEAT_INTERVAL_S = 0.01
    backend._OWNERSHIP_LOSS_CLEANUP_TIMEOUT_S = 0.5
    _use_backend(monkeypatch, backend)
    app = _probe_app()

    assert (await _send(app, "GET", PROBE)).status_code == 503  # no claim answered yet
    assert await backend.acquire_telephony_ownership() is True
    await backend.start_heartbeat()
    try:
        assert (await _send(app, "GET", PROBE)).status_code == 200
        # Another process holds the lock now (for example after a failover).
        await FakeRedis(server=server).set(OWNER_LOCK, "host:other")
        assert await _wait_until(lambda: not backend.is_telephony_owner())
        response = await _send(app, "GET", PROBE)
        assert response.status_code == 503 and response.json()["owner"] is False
    finally:
        task = backend._heartbeat_task
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


async def test_probe_through_the_real_stack_is_public_unthrottled_and_touches_no_database_or_redis(mounted, monkeypatch):
    _settings(monkeypatch, gate=None)
    backend = _FlagOnlyBackend(owner=True)
    _use_backend(monkeypatch, backend)
    # The per-address limiter would refuse this caller if it were asked.
    mounted.limiter.check_all_tiers.return_value = (False, {}, "synthetic denied bucket")
    response = await _send(mounted.app, "GET", PROBE)
    assert response.status_code == 200, response.text
    assert response.json() == {"owner": True, "telephony_enabled": True, "call_control_connected": True}
    mounted.limiter.check_all_tiers.assert_not_awaited()
    mounted.pool.fetchval.assert_not_awaited()
    mounted.redis.get.assert_not_awaited()
    mounted.redis.ping.assert_not_awaited()
    assert mounted.authentication_calls == []
    assert set(backend.reads) <= {"is_telephony_owner", "telephony_ownership_decided"}

    backend.owner = False
    response = await _send(mounted.app, "GET", PROBE)
    assert response.status_code == 503 and set(response.json()) == PROBE_FIELDS


async def test_probe_is_documented_as_public_with_its_body_for_200_and_503(mounted):
    schema = mounted.app.openapi()
    operation = schema["paths"][PROBE]["get"]
    assert operation["security"] == []
    for status in ("200", "503"):
        body = operation["responses"][status]["content"]["application/json"]["schema"]
        while "$ref" in body:
            body = schema["components"]["schemas"][body["$ref"].rsplit("/", 1)[1]]
        assert set(body["properties"]) == PROBE_FIELDS


# ── the call-route set comes from one place and equals nginx's ──────────


def test_the_gate_uses_exactly_the_call_routes_nginx_sends_to_the_call_process():
    from app.core.call_route_owner_gate import CALL_ROUTE_RULES

    nginx = [rule for rule, upstream in _nginx_rules() if upstream == "talky_call"]
    assert nginx, "no call routes parsed from the nginx map"
    assert len(set(CALL_ROUTE_RULES)) == len(CALL_ROUTE_RULES)
    missing = sorted(set(nginx) - set(CALL_ROUTE_RULES))
    extra = sorted(set(CALL_ROUTE_RULES) - set(nginx))
    assert not missing and not extra, f"missing from the gate: {missing}; not in nginx: {extra}"


@pytest.mark.parametrize("method,path", CALL_SAMPLES + LOOKALIKES + EXEMPT_HTTP)
def test_the_gate_matches_a_request_like_the_nginx_map(method, path):
    from app.core.call_route_owner_gate import is_call_route

    assert is_call_route(method, path) is (_nginx_upstream(method, path) == "talky_call")


def test_the_gate_is_the_outermost_middleware(mounted):
    from app.core.call_route_owner_gate import StandbyCallRouteGate

    assert mounted.app.user_middleware[0].cls is StandbyCallRouteGate


# ── the gate: setting unset ─────────────────────────────────────────────


@pytest.mark.parametrize("value", [None, "", "false", "0", "no", "off"])
@pytest.mark.parametrize("method,path", CALL_SAMPLES[:1] + CALL_SAMPLES[-1:])
async def test_setting_unset_a_standbys_call_routes_run_as_before_and_the_owner_is_not_asked(
        monkeypatch, value, method, path):
    _settings(monkeypatch, gate=value)
    backend = _FlagOnlyBackend(owner=False)
    _use_backend(monkeypatch, backend)
    app, seen = _gate_app()
    response = await _send(app, method, path)
    assert response.status_code == 200 and response.json() == {"reached": True}
    assert seen == [("dependency", method, path), ("handler", method, path)]
    assert backend.reads == []


async def test_setting_unset_the_real_stack_still_reaches_authentication(mounted, monkeypatch):
    _settings(monkeypatch, gate=None)
    backend = _FlagOnlyBackend(owner=False)
    _use_backend(monkeypatch, backend)
    # The site's own Origin passes the CSRF check, as a browser's would.
    response = await _send(mounted.app, "POST", f"/api/v1/calls/{CALL_ID}/hangup",
                           headers={"Origin": mounted.settings.allowed_origins[0]})
    assert response.status_code == 401, response.text
    reached = mounted.authentication_calls
    assert reached, "the request never reached its sign-in dependency"
    assert backend.reads == []


# ── the gate: setting on ────────────────────────────────────────────────


@pytest.mark.parametrize("value", ["true", "1", "yes", "on", "TRUE"])
@pytest.mark.parametrize("method,path", CALL_SAMPLES)
async def test_standby_refuses_every_call_route_before_any_dependency_or_handler(monkeypatch, value, method, path):
    _settings(monkeypatch, gate=value)
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=False))
    app, seen = _gate_app()
    _assert_refused(await _send(app, method, path))
    assert seen == []


@pytest.mark.parametrize("method,path", LOOKALIKES + EXEMPT_HTTP)
async def test_standby_serves_lookalikes_health_checks_and_the_probe(monkeypatch, method, path):
    _settings(monkeypatch, gate="true")
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=False))
    app, seen = _gate_app()
    response = await _send(app, method, path)
    assert response.status_code == 200, response.text
    assert seen == [("dependency", method, path), ("handler", method, path)]


async def test_the_owner_is_never_gated_and_a_lost_lock_is_seen_on_the_next_request(monkeypatch):
    _settings(monkeypatch, gate="true")
    backend = _FlagOnlyBackend(owner=True)
    _use_backend(monkeypatch, backend)
    app, seen = _gate_app()
    for method, path in CALL_SAMPLES:
        assert (await _send(app, method, path)).status_code == 200
    assert len(seen) == 2 * len(CALL_SAMPLES)
    backend.owner = False
    _assert_refused(await _send(app, "POST", "/api/v1/campaigns/c1/pause"))
    backend.owner = True
    assert (await _send(app, "POST", "/api/v1/campaigns/c1/pause")).status_code == 200


async def test_an_undecided_process_is_gated(monkeypatch):
    _settings(monkeypatch, gate="true")
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=True, decided=False))
    app, seen = _gate_app()
    _assert_refused(await _send(app, "POST", "/api/v1/sip/telephony/call"))
    assert seen == []


async def test_the_dashboard_process_is_never_gated_and_never_asks(monkeypatch):
    _settings(monkeypatch, gate="true", telephony=False)
    backend = _FlagOnlyBackend(owner=False)
    _use_backend(monkeypatch, backend)
    app, seen = _gate_app()
    for method, path in CALL_SAMPLES:
        assert (await _send(app, method, path)).status_code == 200
    assert backend.reads == []


async def test_the_real_stack_refuses_before_authentication_rate_limit_or_database(mounted, monkeypatch):
    _settings(monkeypatch, gate="true")
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=False))
    response = await _send(mounted.app, "POST", f"/api/v1/calls/{CALL_ID}/hangup")
    _assert_refused(response)
    assert mounted.authentication_calls == []
    mounted.limiter.check_all_tiers.assert_not_awaited()
    mounted.pool.fetchval.assert_not_awaited()
    mounted.redis.get.assert_not_awaited()
    # A route that is not a call route still runs normally on the standby.
    response = await _send(mounted.app, "GET", "/api/v1/healthz/live")
    assert response.status_code == 200 and response.json()["alive"] is True


# ── WebSockets ──────────────────────────────────────────────────────────


def test_a_gated_websocket_is_refused_during_the_handshake(monkeypatch):
    _settings(monkeypatch, gate="true")
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=False))
    app, seen = _gate_app()
    client = TestClient(app)
    for path in ("/api/v1/twilio/media-stream", "/api/v1/vonage/ws-audio/u1",
                 "/api/v1/sip/telephony/ws-audio-x/u1"):
        with pytest.raises(WebSocketDenialResponse) as caught:
            with client.websocket_connect(path):
                pass
        assert caught.value.status_code == 503
        assert json.loads(caught.value.content)["error"]["code"] == CODE
    assert seen == []


def test_the_gateway_audio_websocket_is_exempt_and_the_owner_is_not_gated(monkeypatch):
    _settings(monkeypatch, gate="true")
    backend = _FlagOnlyBackend(owner=False)
    _use_backend(monkeypatch, backend)
    app, seen = _gate_app()
    client = TestClient(app)
    with client.websocket_connect("/api/v1/sip/telephony/ws-audio/u1") as ws:
        assert ws.receive_text() == "reached"
    backend.owner = True
    with client.websocket_connect("/api/v1/twilio/media-stream") as ws:
        assert ws.receive_text() == "reached"
    assert [path for _, _, path in seen] == ["/api/v1/sip/telephony/ws-audio/u1", "/api/v1/twilio/media-stream"]


async def test_without_the_denial_extension_a_gated_websocket_is_closed_before_accept(monkeypatch):
    from app.core.call_route_owner_gate import StandbyCallRouteGate

    _settings(monkeypatch, gate="true")
    _use_backend(monkeypatch, _FlagOnlyBackend(owner=False))
    inner_calls: list[str] = []

    async def inner(scope, receive, send):
        inner_calls.append(scope["path"])

    async def receive():
        return {"type": "websocket.connect"}

    sent: list[dict] = []

    async def send(message):
        sent.append(message)

    gate = StandbyCallRouteGate(inner)
    await gate({"type": "websocket", "path": "/api/v1/twilio/media-stream", "headers": [], "extensions": {}},
               receive, send)
    assert inner_calls == []
    assert sent == [{"type": "websocket.close", "code": 1013, "reason": CODE}]
