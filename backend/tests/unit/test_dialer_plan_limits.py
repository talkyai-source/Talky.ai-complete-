"""A full plan makes a contact wait. It never uses up the contact's attempts.

The database refuses a call row above the plan's limits. The dialer took that
refusal for a failed call: after one retry the contact was marked failed
although nobody had called.
"""
from unittest.mock import AsyncMock

import pytest
from asyncpg import CheckViolationError

from app.domain.models.dialer_job import CallOutcome, JobStatus
from app.domain.services.appsumo.messages import LIMIT_MESSAGES
from app.domain.services.call_issue_advice import advise
from app.domain.services.dialer.block_reasons import BlockCode, classify
from tests.unit.test_bh_dialer_guard_transient import _base_worker, _job


def _worker(monkeypatch, error):
    worker, released = _base_worker(), []
    worker._evaluate_call_guard = AsyncMock(return_value="allow")
    worker._create_call_intent = AsyncMock(side_effect=error)
    worker._publish_block = AsyncMock()
    pacing = "app.domain.services.dialer.global_pacing."
    monkeypatch.setattr(pacing + "claim_tenant_dial_slot", AsyncMock(return_value=0))
    monkeypatch.setattr(pacing + "claim_platform_dial_slot", AsyncMock(return_value=0))
    monkeypatch.setattr(pacing + "release_tenant_dial_slot", AsyncMock(side_effect=lambda *_: released.append("tenant")))
    monkeypatch.setattr(pacing + "release_platform_dial_slot", AsyncMock(side_effect=lambda *_: released.append("platform")))
    return worker, released


def _refusal(text):
    error = CheckViolationError(text)
    error.message = text
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize("code,wait", [("deal_concurrency", 60), ("deal_users", 600), ("deal_campaigns", 600),
                                       ("deal_agents", 600), ("license_revoked", 600)])
async def test_a_full_plan_waits_on_the_same_attempt(monkeypatch, code, wait):
    worker, released = _worker(monkeypatch, _refusal(code))
    job = _job()
    attempt = job.attempt_number
    await worker.process_job(job)

    worker._make_call.assert_not_awaited()
    assert sorted(released) == ["platform", "tenant"]
    worker.queue_service.schedule_retry.assert_not_awaited()
    worker.queue_service.mark_failed.assert_not_awaited()
    assert job.attempt_number == attempt
    assert worker.queue_service._redefer_inflight.call_args.kwargs["delay_seconds"] == wait
    assert {call.args[1] for call in worker._update_job_status.call_args_list} == {JobStatus.RETRY_SCHEDULED}
    assert worker._publish_block.call_args.args[1] == code


@pytest.mark.asyncio
async def test_any_other_refused_row_is_still_a_failure(monkeypatch):
    worker, _ = _worker(monkeypatch, _refusal("calls_duration_nonnegative"))
    job = _job()
    await worker.process_job(job)
    assert job.last_outcome is CallOutcome.FAILED


@pytest.mark.parametrize("code", sorted(LIMIT_MESSAGES))
def test_the_customer_reads_the_plan_reason(code):
    reason = classify(code)
    assert reason.message == LIMIT_MESSAGES[code]
    assert advise(code).suggestion == LIMIT_MESSAGES[code]
    assert reason.code is (BlockCode.MAX_CONCURRENT_CALLS if code == "deal_concurrency" else BlockCode.PLAN_LIMIT)
