"""Each Stripe repair has an independent, bounded worker loop and is cancelled on exit."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domain.services import billing_service
from app.workers import reminder_worker


@pytest.fixture(params=[("_stripe_topups_loop", "stripe_topup_sweep", "sweep_stripe_topups"),
                        ("_stripe_plan_disputes_loop", "stripe_plan_disputes", "stop_disputed_plans")])
def loop(request, monkeypatch):
    from importlib import import_module

    entry_point, module_name, fn = request.param
    worker = reminder_worker.ReminderWorker()
    worker.running = True
    worker._db_pool = object()
    billing = SimpleNamespace(billing_mode="test")
    repair = AsyncMock(return_value={"checked": 0})
    monkeypatch.setattr(billing_service, "BillingService", lambda client: billing)
    module = import_module("app.domain.services." + module_name)
    monkeypatch.setattr(module, fn, repair)
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)
        worker.running = False

    monkeypatch.setattr(reminder_worker.asyncio, "sleep", sleep)
    return SimpleNamespace(worker=worker, run=getattr(worker, entry_point), repair=repair, billing=billing, sleeps=sleeps)


async def test_repairs_configured_billing_even_with_buying_disabled(loop, monkeypatch):
    monkeypatch.setenv("BILLING_TOPUPS_LIVE_ENABLED", "false")
    await loop.run()
    loop.repair.assert_awaited_once_with(loop.worker._db_pool, billing=loop.billing)
    assert len(loop.sleeps) == 1 and 290 < loop.sleeps[0] <= 300


async def test_repair_mode_gate(loop):
    loop.billing.billing_mode = "disabled"
    await loop.run()
    loop.repair.assert_not_awaited()
    assert len(loop.sleeps) == 1


async def test_repair_deadline_preserves_worker(loop, caplog):
    loop.worker.STRIPE_REPAIR_TIMEOUT = 0.01
    async def slow(*args, **kwargs):
        await asyncio.Event().wait()
    loop.repair.side_effect = slow
    await loop.run()
    assert "failed: TimeoutError" in caplog.text and len(loop.sleeps) == 1


async def test_worker_cancels_both_registered_repairs(monkeypatch):
    worker = reminder_worker.ReminderWorker()
    started, finished = set(), set()

    def task(name):
        async def wait():
            started.add(name)
            try:
                await asyncio.Event().wait()
            finally:
                finished.add(name)
        return wait

    for name in ("_stripe_topups_loop", "_stripe_plan_disputes_loop", "_heartbeat", "_crm_delivery_loop",
                 "_voice_callback_loop", "_billing_delivery_loop", "_topup_usage_loop", "_paypal_plans_loop",
                 "_paypal_topups_loop", "_connector_refresh_loop", "_campaign_alert_loop"):
        monkeypatch.setattr(worker, name, task(name))
    monkeypatch.setattr(worker, "initialize", AsyncMock())
    monkeypatch.setattr(worker, "shutdown", AsyncMock())
    worker.POLL_INTERVAL = 0

    async def finish():
        worker.running = False
        return 0

    monkeypatch.setattr(worker, "_process_due_reminders", finish)
    await worker.run()
    assert {"_stripe_topups_loop", "_stripe_plan_disputes_loop"} <= started == finished
