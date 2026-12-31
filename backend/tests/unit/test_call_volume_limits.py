"""The guard's volume limits: failure behaviour and the wait the dialer keeps."""
import json
from contextlib import asynccontextmanager
from datetime import datetime, timezone

import pytest

from app.domain.services import call_guard as cg
from app.domain.services import call_volume_limits as volume
from app.workers.dialer_worker import DialerWorker
from tests.unit.test_op05_pacing_holds import pacing_worker

TENANT = "00000000-0000-4000-8000-000000000042"


async def test_a_failed_count_lets_the_call_through_and_says_so(monkeypatch, caplog):
    @asynccontextmanager
    async def broken(_pool, _tenant):
        raise ConnectionError("db down")
        yield  # pragma: no cover

    monkeypatch.setattr(volume, "acquire_with_tenant", broken)
    over = await volume.check_volume_limits(
        object(), tenant_id=TENANT, tenant_limits=cg.TenantCallLimits(), partner_id=TENANT,
        partner_limits=cg.PartnerLimits(), call_id=None, concurrency_limiter=None)
    assert over is None
    assert "call volume limits not checked" in caplog.text
    assert "partner call limits not checked" in caplog.text


@pytest.mark.parametrize("asked,held", [(None, 60), (7, 60), (240, 240), (80000, 900)])
async def test_the_dialer_keeps_the_guards_wait_within_1_and_15_minutes(monkeypatch, asked, held):
    async def evaluate(self, **_):
        return cg.GuardResult(
            decision=cg.GuardDecision.THROTTLE, tenant_id=TENANT, phone_number="+442079460100",
            check_results=[], failed_checks=[cg.GuardCheck.RATE_LIMIT], total_latency_ms=0,
            retry_after_seconds=asked)

    monkeypatch.setattr(cg.CallGuard, "evaluate", evaluate)
    worker = DialerWorker.__new__(DialerWorker)
    worker._db_pool = worker._redis = None
    job = type("Job", (), dict(tenant_id=TENANT, campaign_id=None, lead_id=None, job_id="j",
                               phone_number="+442079460100"))()
    assert await worker._evaluate_call_guard(job, rules=None) == "throttle"
    assert worker._guard_throttle_delay == held


async def test_a_throttled_job_is_redeferred_for_that_wait(monkeypatch):
    worker, job, queue, _ = await pacing_worker(monkeypatch, "call_guard_throttled")
    worker._guard_throttle_delay = 600
    try:
        before = datetime.now(timezone.utc).timestamp()
        await worker.process_job(job)
        (payload, due), = await queue._redis.zrange(queue.SCHEDULED_ZSET, 0, -1, withscores=True)
        assert json.loads(payload)["attempt_number"] == 1
        assert before + 600 <= due <= datetime.now(timezone.utc).timestamp() + 600
        worker._make_call.assert_not_awaited()
    finally:
        await queue._redis.aclose()


def test_the_throttle_answer_carries_the_failed_checks_wait():
    guard = cg.CallGuard(db_pool=object())
    known = cg.CheckResult(check=cg.GuardCheck.RATE_LIMIT, passed=False,
                           details={"retry_after_seconds": 1234})
    unknown = cg.CheckResult(check=cg.GuardCheck.RATE_LIMIT, passed=False)
    assert guard._get_retry_after_seconds([known]) == 1234
    assert guard._get_retry_after_seconds([unknown]) == 60
