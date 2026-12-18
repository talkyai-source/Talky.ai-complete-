"""The standby ownership loop of the call process.

Only the call process holding the phone (ARI owner) lock connects ARI. Before
this loop a process that did not get the lock tried six more times and stopped, the
plain acquire granted the lock on a Redis error, and a process that lost the
lock never tried again.

With ``TELEPHONY_STANDBY_RETRY_FOREVER`` and ``TELEPHONY_OWNERSHIP_STRICT`` on,
a non-owner keeps trying for as long as it runs, a Redis error never makes it
the owner, and after losing the lock it goes back to being a standby. With both
unset the behaviour is today's (first test).

The lifespan tests drive the real ``app.main.lifespan`` with two
``RedisBackedStateBackend`` instances on ONE fakeredis server. ``main.asyncio``
is replaced by a proxy whose ``sleep`` only yields, so a 50 s retry period
costs nothing; the heartbeat timings of each backend are shrunk the same way.
Nothing here touches a real Redis, a real Asterisk or the network.
"""
from __future__ import annotations

import asyncio
import importlib
import logging
from unittest.mock import AsyncMock

import pytest
from fakeredis import FakeServer
from fakeredis.aioredis import FakeRedis
from fastapi import FastAPI

# Imported at collection: importing the app configures logging, which would
# otherwise drop caplog's handler for the first test that imports it.
from app import main as app_main

OWNER_LOCK = "telephony:ari_owner"
FOREVER = "TELEPHONY_STANDBY_RETRY_FOREVER"
STRICT = "TELEPHONY_OWNERSHIP_STRICT"


# ── helpers ─────────────────────────────────────────────────────────────


class _FlakyRedis:
    """One client of a shared fakeredis server.

    ``down = True`` makes every command raise, as an unreachable Redis does.
    ``fail_next[name] = n`` makes the next ``n`` calls of one command raise.
    """

    def __init__(self, server: FakeServer):
        self._inner = FakeRedis(server=server)
        self.down = False
        self.fail_next: dict[str, int] = {}

    def __getattr__(self, name):
        attr = getattr(self._inner, name)
        if not callable(attr):
            return attr

        def call(*args, **kwargs):
            if self.down:
                raise ConnectionError("redis unreachable")
            if self.fail_next.get(name, 0) > 0:
                self.fail_next[name] -= 1
                raise ConnectionError(f"redis {name} failed")
            return attr(*args, **kwargs)

        return call


def _backend(server: FakeServer, pod: str):
    from app.domain.services.telephony.session_registry import SessionRegistry
    from app.domain.services.telephony.state_backend import RedisBackedStateBackend

    redis = _FlakyRedis(server)
    backend = RedisBackedStateBackend(SessionRegistry(redis, pod))
    # Milliseconds instead of 20 s / 3 s / 40 s; the lock TTL stays 60 s.
    backend._HEARTBEAT_INTERVAL_S = 0.01
    backend._HEARTBEAT_RETRY_INTERVAL_S = 0.01
    backend._OWNERSHIP_FENCE_DEADLINE_S = 0.05
    backend._OWNERSHIP_LOSS_CLEANUP_TIMEOUT_S = 0.5
    return backend, redis


def _count_acquires(backend) -> list[str]:
    """Record every ownership claim the process makes (plain or strict)."""
    seen: list[str] = []
    plain = backend.acquire_telephony_ownership
    strict = backend.acquire_telephony_ownership_strict

    async def counted_plain():
        seen.append("plain")
        return await plain()

    async def counted_strict():
        seen.append("strict")
        return await strict()

    backend.acquire_telephony_ownership = counted_plain
    backend.acquire_telephony_ownership_strict = counted_strict
    return seen


async def _lock_holder(server: FakeServer):
    value = await FakeRedis(server=server).get(OWNER_LOCK)
    return value.decode() if value is not None else None


async def _wait_until(predicate, timeout: float = 5.0) -> bool:
    loop = asyncio.get_running_loop()
    end = loop.time() + timeout
    while loop.time() < end:
        if predicate():
            return True
        await asyncio.sleep(0.005)
    return bool(predicate())


def _settings(monkeypatch, *, forever: bool, strict: bool) -> None:
    for name, on in ((FOREVER, forever), (STRICT, strict)):
        if on:
            monkeypatch.setenv(name, "true")
        else:
            monkeypatch.delenv(name, raising=False)


class _Sleeps:
    """Stand-in for ``main.asyncio``: real asyncio, but ``sleep`` only yields."""

    def __init__(self):
        self.delays: list[float] = []

    def __getattr__(self, name):
        return getattr(asyncio, name)

    async def sleep(self, delay, result=None):
        self.delays.append(delay)
        await asyncio.sleep(0)
        return result


class _Adapter:
    name = "test-adapter"

    def __init__(self):
        self.connected = False
        self.fenced = False
        self.disconnects = 0

    def register_call_event_handlers(self, **_handlers):
        return None

    async def connect(self):
        self.connected = True

    def fence_ownership_loss(self):
        self.fenced = True
        self.connected = False

    async def disconnect(self, **_kwargs):
        self.disconnects += 1
        self.connected = False

    def owned_call_ids(self):
        return set()


class _Container:
    db_pool = None
    redis = None
    redis_pubsub = None

    async def startup(self):
        return None

    async def shutdown(self):
        return None


class _Harness:
    """Drives the real ``app.main.lifespan`` for one call process."""

    def __init__(self, monkeypatch, state):
        import app.core.container as container_module
        import app.core.legacy_campaign_audit as legacy_audit
        import app.core.prod_gate as prod_gate
        import app.core.redis_durability as redis_durability
        import app.core.sentry_init as sentry_init
        import app.core.telemetry as telemetry
        import app.core.validation as validation
        import app.domain.services.provider_cost_ledger as provider_cost_ledger
        import app.infrastructure.telephony.adapter_factory as adapter_factory
        from app.api.v1.endpoints import telephony_bridge
        from app.core import inbound_startup, readiness
        from app.domain.services.telephony import adapter_registry, lifecycle, state_backend

        main = app_main
        self.main = main
        self.sleeps = _Sleeps()
        self.adapters: list[_Adapter] = []
        self.connects: list[int] = []
        self.recovered: list[int] = []

        async def create_adapter(_adapter_type):
            adapter = _Adapter()
            self.adapters.append(adapter)
            return adapter

        async def recover():
            self.recovered.append(1)
            return 0

        monkeypatch.setenv("ENVIRONMENT", "development")
        monkeypatch.delenv("TELEPHONY_ENABLED", raising=False)
        monkeypatch.setattr(main, "asyncio", self.sleeps)
        monkeypatch.setattr(main, "_flush_audit_logger", AsyncMock())
        monkeypatch.setattr(container_module, "get_container", lambda: _Container())
        monkeypatch.setattr(prod_gate, "enforce_production_gate", lambda: None)
        monkeypatch.setattr(sentry_init, "init_sentry", lambda: None)
        monkeypatch.setattr(telemetry, "setup_telemetry", lambda _app: None)
        monkeypatch.setattr(telemetry, "shutdown_telemetry", lambda: None)
        monkeypatch.setattr(validation, "validate_providers_on_startup", lambda **_kw: None)
        monkeypatch.setattr(redis_durability, "probe_redis_durability", AsyncMock())
        monkeypatch.setattr(legacy_audit, "audit_legacy_campaigns", AsyncMock())
        monkeypatch.setattr(legacy_audit, "log_audit_summary", lambda _result: None)
        bodies = importlib.import_module("app.services.scripts.prompts.bodies")
        monkeypatch.setattr(bodies, "record_current_versions", AsyncMock(return_value=0))
        monkeypatch.setattr(bodies, "load_cache", AsyncMock(return_value=0))
        monkeypatch.setattr(provider_cost_ledger, "start_flusher", AsyncMock())
        monkeypatch.setattr(provider_cost_ledger, "stop_flusher", AsyncMock())
        monkeypatch.setattr(
            inbound_startup, "platform_inbound_enabled", AsyncMock(return_value=False)
        )
        monkeypatch.setattr(inbound_startup, "validate_production_inbound_database_role", AsyncMock())
        monkeypatch.setattr(
            inbound_startup, "validate_production_inbound_adapter", lambda **_kw: None
        )
        monkeypatch.setattr(
            inbound_startup, "validate_production_inbound_state_backend", lambda **_kw: None
        )
        monkeypatch.setattr(state_backend, "get_state_backend", lambda: state)
        monkeypatch.setattr(
            adapter_factory.CallControlAdapterFactory, "create", staticmethod(create_adapter)
        )
        monkeypatch.setattr(telephony_bridge, "_adapter", None)
        monkeypatch.setattr(adapter_registry, "_adapter_getter", lambda: telephony_bridge._adapter)
        monkeypatch.setattr(
            telephony_bridge,
            "ensure_session_management_started",
            lambda: self.connects.append(1),
        )
        monkeypatch.setattr(lifecycle, "recover_orphaned_calls", recover)
        # The real drain flag, restored after the test (begin_drain sets it).
        monkeypatch.setattr(readiness, "_draining", False)
        monkeypatch.setattr(readiness, "_drain_started_at", 0.0)
        self.app = FastAPI()
        self.app.state._loop_lag_heartbeat_started = True

    def lifespan(self):
        return self.main.lifespan(self.app)


def _standby_tasks() -> list[asyncio.Task]:
    return [
        task
        for task in asyncio.all_tasks()
        if task.get_name() == "telephony_standby_loop" and not task.done()
    ]


# ── 1. settings unset: today's behaviour ───────────────────────────────


@pytest.mark.asyncio
async def test_settings_unset_standby_stops_after_six_tries_as_today(monkeypatch, caplog):
    """Runs unchanged on the code before the loop moved: six tries 50 s apart, then stop."""
    _settings(monkeypatch, forever=False, strict=False)
    server = FakeServer()
    owner, _ = _backend(server, "host:owner")
    assert await owner.acquire_telephony_ownership() is True  # held throughout
    standby, _ = _backend(server, "host:standby")
    acquires = _count_acquires(standby)
    harness = _Harness(monkeypatch, standby)

    with caplog.at_level(logging.WARNING):
        async with harness.lifespan():
            assert await _wait_until(
                lambda: "Telephony ownership NOT acquired after retries" in caplog.text
            )
            for _ in range(50):
                await asyncio.sleep(0)
            assert acquires == ["plain"] * 7  # the boot claim + six retries
            assert harness.sleeps.delays == [50] * 6
            assert standby.is_telephony_owner() is False
            assert harness.connects == []
            assert await _lock_holder(server) == "host:owner"

    assert "Will retry ownership for ~5 minutes." in caplog.text
    await owner.shutdown()


# ── 2. retry forever ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retry_forever_takes_over_after_more_than_six_failed_tries(monkeypatch):
    _settings(monkeypatch, forever=True, strict=True)
    server = FakeServer()
    owner, _ = _backend(server, "host:owner")
    assert await owner.acquire_telephony_ownership_strict() is True
    standby, _ = _backend(server, "host:standby")
    acquires = _count_acquires(standby)
    harness = _Harness(monkeypatch, standby)

    async with harness.lifespan():
        assert await _wait_until(lambda: len(acquires) >= 12), (
            f"the standby stopped trying after {len(acquires)} claims"
        )
        assert standby.is_telephony_owner() is False
        assert harness.connects == []

        await owner.shutdown()  # the owner releases the lock

        assert await _wait_until(standby.is_telephony_owner), "no take-over after release"
        assert await _wait_until(lambda: harness.connects and harness.recovered)
        assert await _lock_holder(server) == "host:standby"
        assert set(acquires) == {"strict"}
        # 50 s plus a small jitter between tries, never a hot loop.
        tries = [d for d in harness.sleeps.delays if d >= 50]
        assert tries and all(50 <= d <= 55 for d in tries)


# ── 3. strict: a Redis error is never ownership ────────────────────────


@pytest.mark.asyncio
async def test_strict_redis_error_never_makes_the_process_owner(monkeypatch):
    _settings(monkeypatch, forever=True, strict=True)
    server = FakeServer()
    standby, redis = _backend(server, "host:standby")
    redis.down = True  # unreachable from before the first claim
    acquires = _count_acquires(standby)
    harness = _Harness(monkeypatch, standby)

    async with harness.lifespan():
        assert standby.is_telephony_owner() is False, "a Redis error made it the owner"
        assert await _wait_until(lambda: len(acquires) >= 8)
        assert standby.is_telephony_owner() is False
        assert harness.connects == [] and harness.adapters == []
        assert set(acquires) == {"strict"}

        # Redis answers again and nobody holds the lock: now it takes over.
        redis.down = False
        assert await _wait_until(standby.is_telephony_owner)
        assert await _wait_until(lambda: harness.connects)
        assert await _lock_holder(server) == "host:standby"


@pytest.mark.asyncio
async def test_strict_owner_whose_first_heartbeat_fails_still_renews_or_fences(monkeypatch):
    """An owner must never hold the lock with nobody renewing it."""
    _settings(monkeypatch, forever=True, strict=True)
    server = FakeServer()
    proc, redis = _backend(server, "host:proc")
    redis.fail_next["exists"] = 1  # the strict heartbeat's read-back fails once
    harness = _Harness(monkeypatch, proc)

    async with harness.lifespan():
        assert proc.is_telephony_owner() is True
        assert proc.strict_ownership_active is True
        task = proc._heartbeat_task
        assert task is not None and not task.done()

        redis.down = True  # Redis stays unreachable past the fence deadline
        assert await _wait_until(lambda: not proc.is_telephony_owner())
        assert await _wait_until(lambda: harness.adapters[0].fenced)
        redis.down = False


# ── 4. lose the lock, go back to standby, own it again ─────────────────


@pytest.mark.asyncio
async def test_lost_lock_goes_back_to_standby_and_can_own_again(monkeypatch):
    _settings(monkeypatch, forever=True, strict=True)
    server = FakeServer()
    proc, _ = _backend(server, "host:proc")
    other = FakeRedis(server=server)
    harness = _Harness(monkeypatch, proc)

    async with harness.lifespan():
        assert proc.is_telephony_owner() is True
        first = harness.adapters[0]
        assert first.connected

        # Another process holds the lock now (for example after a failover).
        await other.set(OWNER_LOCK, "host:other")
        assert await _wait_until(lambda: not proc.is_telephony_owner())
        assert await _wait_until(lambda: first.fenced)

        # It released it again: the same process takes over once more.
        await other.delete(OWNER_LOCK)
        assert await _wait_until(proc.is_telephony_owner), "never tried again after the loss"
        assert await _wait_until(lambda: len(harness.adapters) == 2)
        second = harness.adapters[1]
        assert await _wait_until(lambda: second.connected)
        assert await _lock_holder(server) == "host:proc"

        # A second loss is drained again: the marker from the first loss was
        # reset on the re-acquire, so the new adapter is fenced too.
        await other.set(OWNER_LOCK, "host:other")
        assert await _wait_until(lambda: not proc.is_telephony_owner())
        assert await _wait_until(lambda: second.fenced), "second loss was not drained"

        await other.delete(OWNER_LOCK)
        assert await _wait_until(proc.is_telephony_owner)


@pytest.mark.asyncio
async def test_same_process_recovery_does_not_reanimate_pre_loss_sessions(monkeypatch):
    """A new ownership period needs a fresh ledger heartbeat, even on the same host."""
    from app.domain.services.telephony import adapter_registry, session_registry

    _settings(monkeypatch, forever=True, strict=True)
    monkeypatch.setattr(adapter_registry, "_adapter_getter", lambda: None)
    server = FakeServer()
    proc, redis = _backend(server, "host:proc")
    reg = proc._registry
    lost = asyncio.Event()
    proc.add_ownership_loss_callback(lost.set)
    try:
        assert await proc.acquire_telephony_ownership_strict()
        await reg.write_heartbeat_strict(60)
        old = reg.pod_id
        await reg.register_call("original", state="active")
        assert await proc.recover_orphans() == []

        await redis.set(OWNER_LOCK, "host:other")
        await proc._handle_ownership_loss("another process took the lock")
        assert lost.is_set()
        assert await _lock_holder(server) == "host:other"
        assert not await proc.acquire_telephony_ownership_strict()
        await redis.delete(OWNER_LOCK)
        assert await proc.acquire_telephony_ownership_strict()
        assert await _lock_holder(server) == "host:proc"
        await reg.write_heartbeat_strict(60)
        await reg.register_call("new", state="active")
        assert await proc.recover_orphans() == []  # wait until old heartbeat expires
        await redis.delete(session_registry._heartbeat_key(old))
        assert [r["call_id"] for r in await proc.recover_orphans()] == ["original"]
        assert await reg.is_incarnation_alive(reg.pod_id)
        assert await reg.renew_ari_ownership_strict(60)
        assert [row["call_id"] for row in await reg.list_own_calls()] == ["new"]
    finally:
        await proc.shutdown()
    assert await _lock_holder(server) is None


@pytest.mark.asyncio
async def test_standby_heartbeat_outage_does_not_report_a_lost_lock(monkeypatch):
    _settings(monkeypatch, forever=True, strict=True)
    server = FakeServer()
    proc, redis = _backend(server, "host:standby")
    lost = asyncio.Event()
    proc.add_ownership_loss_callback(lost.set)
    await redis.set(OWNER_LOCK, "host:other")
    try:
        assert not await proc.acquire_telephony_ownership_strict()
        await proc.start_heartbeat_strict()
        redis.down = True
        await asyncio.sleep(proc._OWNERSHIP_FENCE_DEADLINE_S * 3)
        assert not lost.is_set()
        assert not proc._heartbeat_task.done()
        assert not proc.is_telephony_owner()
    finally:
        redis.down = False
        await proc.shutdown()
    assert await _lock_holder(server) == "host:other"


@pytest.mark.asyncio
async def test_reclaim_after_redis_outage_has_a_full_lease(monkeypatch):
    """Seeing our old value is insufficient if it is about to expire."""
    _settings(monkeypatch, forever=True, strict=True)
    server = FakeServer()
    proc, redis = _backend(server, "host:proc")
    await redis.set(OWNER_LOCK, "host:proc", ex=5)
    try:
        assert await proc.acquire_telephony_ownership_strict()
        assert await redis.ttl(OWNER_LOCK) > proc._HEARTBEAT_INTERVAL_S + 40
    finally:
        await proc.shutdown()


# ── 5. shutdown ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_shutdown_cancels_the_loop_and_leaves_no_pending_task(monkeypatch):
    _settings(monkeypatch, forever=True, strict=True)
    server = FakeServer()
    owner, _ = _backend(server, "host:owner")
    assert await owner.acquire_telephony_ownership_strict() is True
    standby, _ = _backend(server, "host:standby")
    acquires = _count_acquires(standby)
    harness = _Harness(monkeypatch, standby)

    async with harness.lifespan():
        assert await _wait_until(lambda: len(acquires) >= 3)
        running = _standby_tasks()
        assert len(running) == 1
        loop_task = running[0]
        assert loop_task in harness.app.state.redis_listener_tasks

    assert loop_task.done()
    assert _standby_tasks() == []
    claims_at_exit = len(acquires)
    for _ in range(20):
        await asyncio.sleep(0)
    assert len(acquires) == claims_at_exit
    assert standby.is_telephony_owner() is False
    assert await _lock_holder(server) == "host:owner"
    await owner.shutdown()


# ── 6. two standbys race for a released lock ───────────────────────────


@pytest.mark.asyncio
async def test_two_standbys_never_both_become_owner(monkeypatch):
    _settings(monkeypatch, forever=True, strict=True)
    from app.core import telephony_standby
    from app.domain.services.telephony import lifecycle

    monkeypatch.setattr(lifecycle, "recover_orphaned_calls", AsyncMock(return_value=0))
    monkeypatch.setattr(lifecycle, "wait_for_telephony_application", AsyncMock(return_value=True))

    async def just_yield(_delay):
        await asyncio.sleep(0)

    server = FakeServer()
    for round_no in range(8):
        owner, _ = _backend(server, f"host:owner{round_no}")
        assert await owner.acquire_telephony_ownership_strict() is True
        racers = {}
        taken: list[str] = []
        tasks = []
        for name in ("b", "c"):
            backend, _ = _backend(server, f"host:{name}{round_no}")
            racers[name] = backend

            async def connect(name=name):
                taken.append(name)

            tasks.append(
                telephony_standby.start_standby_loop(
                    backend,
                    connect,
                    strict=True,
                    owner_now=False,
                    sleep=just_yield,
                    should_stop=lambda: False,
                )
            )
        for _ in range(10):
            await asyncio.sleep(0)
        assert taken == []

        await owner.shutdown()
        assert await _wait_until(lambda: len(taken) >= 1)
        for _ in range(50):  # the loser keeps trying meanwhile
            await asyncio.sleep(0)

        owners = [name for name, backend in racers.items() if backend.is_telephony_owner()]
        assert len(owners) == 1, f"round {round_no}: owners={owners}"
        assert taken == owners
        assert await _lock_holder(server) == f"host:{owners[0]}{round_no}"

        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        for backend in racers.values():
            await backend.shutdown()
        assert await _lock_holder(server) is None


@pytest.mark.asyncio
async def test_shutdown_withdraws_owner_probe_before_releasing_to_another_process(monkeypatch):
    from fastapi import Response
    from app.api.v1.endpoints.health_owner import owner_probe
    from app.core.call_route_owner_gate import this_process_owns_the_phones
    from app.domain.services.telephony import state_backend

    monkeypatch.setenv("TELEPHONY_ENABLED", "true")
    server = FakeServer()
    former, _ = _backend(server, "host:former")
    successor, _ = _backend(server, "host:successor")
    monkeypatch.setattr(state_backend, "_STATE_BACKEND", former)
    assert await former.acquire_telephony_ownership_strict()
    assert this_process_owns_the_phones()
    release = former._registry.release_ari_ownership
    observed = []

    async def handoff():
        observed.append(this_process_owns_the_phones())
        await release()
        assert await successor.acquire_telephony_ownership_strict()
        response = Response()
        status = await owner_probe(response)
        observed.append((response.status_code, status.owner))

    monkeypatch.setattr(former._registry, "release_ari_ownership", handoff)
    try:
        await former.shutdown()
        assert observed == [False, (503, False)]
        assert not former.is_telephony_owner()
        assert await _lock_holder(server) == "host:successor"
    finally:
        await successor.shutdown()


@pytest.mark.asyncio
@pytest.mark.parametrize("strict", [True, False])
async def test_late_claim_cannot_reopen_a_stopping_owner(monkeypatch, strict):
    server = FakeServer()
    backend, _ = _backend(server, "host:stopping")
    method = "try_acquire_ari_ownership" + ("_strict" if strict else "")
    claim = getattr(backend._registry, method)
    acquire = (backend.acquire_telephony_ownership_strict if strict
               else backend.acquire_telephony_ownership)
    entered = asyncio.Event()
    resume = asyncio.Event()

    async def delayed(ttl):
        entered.set()
        await resume.wait()
        return await claim(ttl)

    monkeypatch.setattr(backend._registry, method, delayed)
    pending = asyncio.create_task(acquire())
    await asyncio.wait_for(entered.wait(), 2)
    stopping = asyncio.create_task(backend.shutdown())
    await asyncio.sleep(0)
    resume.set()
    granted, _ = await asyncio.wait_for(asyncio.gather(pending, stopping), 2)
    assert granted is False
    assert not backend.is_telephony_owner()
    assert await _lock_holder(server) is None
    assert not await acquire()
    assert await _lock_holder(server) is None


class _PrimarySessions:
    """Two independent Redis paths must contend on the same writable database."""

    def __init__(self):
        self.holder = None
        self.active = set()
        self.attempts = 0
        self.writable = True

    def get_max_size(self):
        return 4

    async def acquire(self, **kwargs):
        pool = self

        class Connection:
            closed = False

            def is_closed(self):
                return self.closed

            async def execute(self, command, *args, **kwargs):
                assert "idle_session_timeout" in command

            async def fetchval(self, command, *args, **kwargs):
                assert not self.closed
                if "pg_advisory_unlock(" in command:
                    if pool.holder is self:
                        pool.holder = None
                        return True
                    return False
                assert "pg_is_in_recovery()" in command
                assert "transaction_read_only" in command
                if not pool.writable:
                    return False
                if "pg_try_advisory_lock(" in command:
                    pool.attempts += 1
                    assert pool.holder is not self, "a session lock must not be stacked"
                    if pool.holder is None:
                        pool.holder = self
                        return True
                    return False
                assert "pg_locks" in command and "pg_backend_pid()" in command
                return pool.holder is self

            def terminate(self):
                self.closed = True
                if pool.holder is self:
                    pool.holder = None

        connection = Connection()
        self.active.add(connection)
        return connection

    async def release(self, connection, **kwargs):
        connection.terminate()
        self.active.remove(connection)


@pytest.fixture
def pair_sessions(monkeypatch):
    from app.core import db, telephony_standby

    _settings(monkeypatch, forever=True, strict=True)
    monkeypatch.setenv("TALKY_MULTI_SERVER", "true")
    primary = _PrimarySessions()
    clock = [100.0]
    monkeypatch.setattr(db, "get_pool", lambda: primary)
    monkeypatch.setattr(telephony_standby, "_owner_clock", lambda: clock[0], raising=False)
    monkeypatch.setattr(telephony_standby, "_wait_owner_grace", AsyncMock(), raising=False)
    return primary, clock, telephony_standby


@pytest.mark.asyncio
async def test_isolated_writable_redis_instances_cannot_each_activate_calls(pair_sessions):
    primary, _, standby = pair_sessions
    left, _ = _backend(FakeServer(), "app1:first")
    right_server = FakeServer()
    right, _ = _backend(right_server, "app2:second")
    assert not left.is_telephony_owner()
    assert await left.acquire_telephony_ownership_strict()
    assert await left.acquire_telephony_ownership_strict()
    assert primary.attempts == 1
    assert not await right.acquire_telephony_ownership_strict()
    assert not right.is_telephony_owner()
    assert await _lock_holder(right_server) is None
    assert len(primary.active) == 1
    standby._wait_owner_grace.assert_awaited_once()
    await left.shutdown()
    assert not primary.active
    assert await right.acquire_telephony_ownership_strict()
    await right.shutdown()
    assert not primary.active


@pytest.mark.asyncio
async def test_paused_owner_cannot_admit_or_renew_after_its_local_deadline(pair_sessions):
    primary, clock, _ = pair_sessions
    owner, _ = _backend(FakeServer(), "app1:paused")
    assert await owner.acquire_telephony_ownership_strict()
    clock[0] += 65
    assert not owner.is_telephony_owner()
    assert await owner._heartbeat_tick() is not None
    assert not await owner.acquire_telephony_ownership_strict()
    await owner.shutdown()
    assert not primary.active


@pytest.mark.asyncio
async def test_redis_can_never_replace_the_primary_check(pair_sessions):
    primary, _, _ = pair_sessions
    owner, _ = _backend(FakeServer(), "app1:blocked")
    primary.writable = False
    assert not await owner.acquire_telephony_ownership_strict()
    assert not primary.active
    primary.writable = True
    assert await owner.acquire_telephony_ownership_strict()
    primary.holder.terminate()
    assert not owner.is_telephony_owner()
    assert await owner._heartbeat_tick() is not None
    await owner.shutdown()
    assert not primary.active


@pytest.mark.asyncio
async def test_detached_pool_proxy_withdraws_proof_without_raising(pair_sessions, monkeypatch):
    primary, _, _ = pair_sessions
    owner, _ = _backend(FakeServer(), "app1:detached")
    assert await owner.acquire_telephony_ownership_strict()

    def detached():
        raise RuntimeError("session no longer attached")

    monkeypatch.setattr(primary.holder, "is_closed", detached)
    assert not owner.is_telephony_owner()
    assert await owner._heartbeat_tick() is not None
    await owner.shutdown()
    assert not primary.active


@pytest.mark.asyncio
async def test_no_ownership_if_redis_lease_vanishes_during_handoff(pair_sessions, monkeypatch):
    primary, _, standby = pair_sessions
    server = FakeServer()
    owner, client = _backend(server, "app1:handoff")

    async def lose_lease():
        assert not owner.is_telephony_owner()
        assert await _lock_holder(server)
        await client.delete(OWNER_LOCK)

    monkeypatch.setattr(standby, "_wait_owner_grace", lose_lease)
    assert not await owner.acquire_telephony_ownership_strict()
    assert not primary.active
    assert not owner.is_telephony_owner()
    assert await _lock_holder(server) is None
    await owner.shutdown()


@pytest.mark.asyncio
async def test_cancelled_handoff_leaves_neither_guard_held(pair_sessions, monkeypatch):
    primary, _, standby = pair_sessions
    server = FakeServer()
    owner, _ = _backend(server, "app1:cancel")
    entered = asyncio.Event()

    async def hold():
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(standby, "_wait_owner_grace", hold)
    pending = asyncio.create_task(owner.acquire_telephony_ownership_strict())
    await asyncio.wait_for(entered.wait(), timeout=1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert await _lock_holder(server) is None
    assert not owner.is_telephony_owner()
    assert not primary.active
    await owner.shutdown()


@pytest.mark.asyncio
async def test_redis_timeout_does_not_keep_a_primary_pool_slot(pair_sessions):
    primary, _, _ = pair_sessions
    owner, client = _backend(FakeServer(), "app1:failed")
    client.down = True
    with pytest.raises(ConnectionError):
        await owner.acquire_telephony_ownership()
    assert not owner.is_telephony_owner()
    assert not primary.active
    client.down = False
    await owner.shutdown()


@pytest.mark.asyncio
async def test_fresh_proof_must_complete_before_previous_proof_expires(pair_sessions, monkeypatch):
    primary, clock, _ = pair_sessions
    owner, _ = _backend(FakeServer(), "app1:slow")
    assert await owner.acquire_telephony_ownership_strict()
    original = owner._registry.renew_ari_ownership_strict

    async def late(ttl):
        result = await original(ttl)
        clock[0] += 65
        return result

    monkeypatch.setattr(owner._registry, "renew_ari_ownership_strict", late)
    reason = await owner._heartbeat_tick()
    assert reason and not owner.is_telephony_owner()
    await owner._handle_ownership_loss(reason)
    assert not primary.active
    await owner.shutdown()
