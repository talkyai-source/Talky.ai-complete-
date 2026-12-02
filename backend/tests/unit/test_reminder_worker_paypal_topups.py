"""The reminder worker's PayPal bundles loop: sweeps when PayPal is set up, bounded, survives errors."""
from __future__ import annotations

import asyncio
import importlib
import logging

import pytest

from app.domain.services import paypal_mode


@pytest.fixture
def world(monkeypatch):
    from app.core import dotenv_compat

    monkeypatch.setattr(dotenv_compat, "load_dotenv", lambda *_args, **_kwargs: False)
    module = importlib.import_module("app.workers.reminder_worker")
    sweep_module = importlib.import_module("app.domain.services.paypal_topup_sweep")
    worker = module.ReminderWorker()
    worker._db_pool = object()
    worker.running = True

    state = {"mode": "test", "switch": "on", "error": None, "block": None,
             "sweeps": 0, "pools": [], "sleeps": []}

    async def fake_sweep(pool, **_kwargs):
        state["sweeps"] += 1
        state["pools"].append(pool)
        if state["block"] is not None:
            await state["block"].wait()
        if state["error"]:
            raise state["error"]
        return {}

    async def fake_sleep(delay):
        state["sleeps"].append(delay)
        worker.running = False

    monkeypatch.setattr(paypal_mode, "paypal_provider_mode", lambda: state["mode"])
    monkeypatch.setattr(paypal_mode, "paypal_topups_switch", lambda: state["switch"])
    monkeypatch.setattr(sweep_module, "sweep_paypal_topups", fake_sweep)
    monkeypatch.setattr(module.asyncio, "sleep", fake_sleep)
    return worker, state


async def test_loop_sweeps_with_the_worker_pool_when_paypal_is_configured(world):
    worker, state = world
    await worker._paypal_topups_loop()
    assert state["sweeps"] == 1 and state["pools"] == [worker._db_pool]
    assert len(state["sleeps"]) == 1 and 290 < state["sleeps"][0] <= 300


async def test_loop_does_not_sweep_when_paypal_is_not_configured(world):
    worker, state = world
    state["mode"] = None
    await worker._paypal_topups_loop()
    assert state["sweeps"] == 0 and len(state["sleeps"]) == 1


async def test_loop_sweeps_even_when_bundle_buying_is_switched_off(world):
    worker, state = world
    state["switch"] = "off"
    await worker._paypal_topups_loop()
    assert state["sweeps"] == 1


async def test_loop_survives_an_exception_and_logs_only_its_type(world, caplog):
    worker, state = world
    marker = "".join(["db", "-", "leak", "-", "marker"])
    state["error"] = RuntimeError(marker)
    caplog.set_level(logging.INFO)
    await worker._paypal_topups_loop()
    assert state["sweeps"] == 1 and len(state["sleeps"]) == 1
    assert "PayPal bundles sweep failed: RuntimeError" in caplog.text
    assert marker not in caplog.text


async def test_loop_bounds_a_slow_pass(world, caplog):
    worker, state = world
    worker.PAYPAL_TOPUP_SWEEP_TIMEOUT = 0.05
    state["block"] = asyncio.Event()
    caplog.set_level(logging.INFO)
    await worker._paypal_topups_loop()
    assert "PayPal bundles sweep failed: TimeoutError" in caplog.text


async def test_loop_logs_that_it_is_alive_on_the_first_and_the_thirteenth_pass(world, caplog, monkeypatch):
    worker, state = world
    caplog.set_level(logging.INFO)
    passes = {"n": 0}

    async def counting_sleep(delay):
        passes["n"] += 1
        if passes["n"] >= 13:
            worker.running = False
        if passes["n"] in (1, 12):
            alive = caplog.text.count("PayPal bundles sweep alive")
            state.setdefault("alive_at", {})[passes["n"]] = alive

    import app.workers.reminder_worker as module
    monkeypatch.setattr(module.asyncio, "sleep", counting_sleep)
    await worker._paypal_topups_loop()
    assert state["sweeps"] == 13
    assert state["alive_at"] == {1: 1, 12: 1}
    assert caplog.text.count("PayPal bundles sweep alive") == 2
