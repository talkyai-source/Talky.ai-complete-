"""Second lock on the call path: every statement names the account itself.

The dialler worker opens its connections with row security bypassed, so for it
the explicit ``tenant_id = $n`` predicate is the only lock. The call-status,
recording and voice-note statements run under a tenant context, but the project
rule is to name the account in the SQL as well, never to lean on RLS alone.

Each test runs the real code on a fake connection that records ``(sql, args)``.
Two kinds of assertion:

* text: the statement carries ``tenant_id = $n`` AND ``$n`` is bound to the
  job's / caller's tenant (never a value read from the row being fetched);
* behaviour: ``OwnedRowConn`` plays a role that bypasses RLS: it returns a row
  whatever the caller asked, unless the SQL itself compares ``tenant_id`` with a
  bound value different from the row's owner. With another account's id the
  function must find nothing / change nothing.
"""
from __future__ import annotations

import re
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID

import pytest

from app.domain.models.calling_rules import CallingRules
from app.domain.models.dialer_job import DialerJob
from app.domain.services import call_feedback_service, call_status, recording_service
from app.domain.services.call_feedback_service import CallFeedbackRepository
from app.domain.services.call_status import CallState, record_call_state
from app.domain.services.recording_service import RecordingService
from app.workers.dialer_worker import DialerWorker

TENANT_A = "a1111111-1111-4111-8111-111111111111"  # the caller / the job's account
TENANT_B = "b2222222-2222-4222-8222-222222222222"  # another account
CAMPAIGN = "c3333333-3333-4333-8333-333333333333"
CALL = "d4444444-4444-4444-8444-444444444444"
LEAD = "e5555555-5555-4555-8555-555555555555"
JOB = "f6666666-6666-4666-8666-666666666666"
FEEDBACK = "a7777777-7777-4777-8777-777777777777"
PREVIOUS = "a8888888-8888-4888-8888-888888888888"
USER = "a9999999-9999-4999-8999-999999999999"


def squash(sql: str) -> str:
    return " ".join(sql.split())


def bound_tenants(sql: str, args: tuple) -> list:
    """Every value the statement compares ``tenant_id`` with, read from its bind slots."""
    return [args[int(n) - 1] for n in re.findall(r"\btenant_id\s*=\s*\$(\d+)", sql, re.I)]


def same(values, tenant: str) -> bool:
    return bool(values) and all(str(v) == tenant for v in values)


class OwnedRowConn:
    """A fake connection whose single row belongs to ``owner``.

    Plays a bypass-RLS role: the row is returned unless the statement's own
    tenant predicate is bound to a different account.
    """

    def __init__(self, owner: str, value, *, execute_hit="UPDATE 1"):
        self.owner = owner
        self.value = value
        self.execute_hit = execute_hit
        self.calls: list[tuple[str, tuple]] = []

    def _visible(self, sql: str, args: tuple) -> bool:
        tenants = bound_tenants(sql, args)
        return not tenants or all(str(t) == self.owner for t in tenants)

    async def fetchval(self, sql, *args):
        self.calls.append((squash(sql), args))
        return self.value if self._visible(squash(sql), args) else None

    async def fetchrow(self, sql, *args):
        self.calls.append((squash(sql), args))
        return self.value if self._visible(squash(sql), args) else None

    async def execute(self, sql, *args):
        self.calls.append((squash(sql), args))
        return self.execute_hit if self._visible(squash(sql), args) else "UPDATE 0"


def worker_on(conn) -> DialerWorker:
    worker = DialerWorker()

    @asynccontextmanager
    async def acquire():
        yield conn

    worker._acquire_db = acquire  # type: ignore[assignment]
    return worker


# ═══════════════════════════════════════════════════════════════════════════
# 1. dialler worker: lookups by lead / campaign id carry the JOB's tenant
# ═══════════════════════════════════════════════════════════════════════════

LOOKUPS = [
    pytest.param("_get_campaign_calling_config", CAMPAIGN, "FROM campaigns", id="campaign-calling-config"),
    pytest.param("_campaign_inflight_calls", CAMPAIGN, "FROM calls", id="campaign-inflight"),
    pytest.param("_get_lead_last_called", LEAD, "FROM leads", id="lead-last-called"),
    pytest.param("_get_lead_timezone", LEAD, "FROM leads", id="lead-timezone"),
    pytest.param("_get_lead_attempts_today", LEAD, "JOIN leads l", id="lead-attempts-today"),
]


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "object_id", "marker"), LOOKUPS)
async def test_dialer_lookup_binds_the_jobs_tenant(method, object_id, marker):
    conn = OwnedRowConn(TENANT_A, None)
    await getattr(worker_on(conn), method)(object_id, TENANT_A)
    ((sql, args),) = conn.calls
    assert marker in sql
    assert args[0] == object_id
    assert bound_tenants(sql, args) == [TENANT_A], f"no tenant predicate bound to the job's tenant\n{sql}\n{args}"


@pytest.mark.asyncio
async def test_repeat_dial_count_looks_the_lead_up_within_the_tenant():
    conn = OwnedRowConn(TENANT_A, 0)
    await worker_on(conn)._get_lead_attempts_today(LEAD, TENANT_A)
    ((sql, args),) = conn.calls
    assert re.search(r"JOIN leads l ON l\.id = \$1 AND l\.tenant_id = \$2", sql)
    assert "c.tenant_id = l.tenant_id" in sql and "c.phone_number = l.phone_number" in sql
    assert args == (LEAD, TENANT_A)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("method", "stored"),
    [("_get_lead_last_called", "2026-11-01T10:00:00"), ("_get_lead_timezone", "Europe/London")],
)
async def test_a_lead_of_another_account_reads_as_nothing(method, stored):
    conn = OwnedRowConn(TENANT_B, stored)  # the lead id belongs to account B
    assert await getattr(worker_on(conn), method)(LEAD, TENANT_A) is None
    # the same row IS returned to its own account: the statement keeps its meaning
    conn = OwnedRowConn(TENANT_B, stored)
    assert await getattr(worker_on(conn), method)(LEAD, TENANT_B) == stored


@pytest.mark.asyncio
async def test_a_lead_of_another_account_counts_no_attempts():
    assert await worker_on(OwnedRowConn(TENANT_B, 4))._get_lead_attempts_today(LEAD, TENANT_A) == 0
    assert await worker_on(OwnedRowConn(TENANT_B, 4))._get_lead_attempts_today(LEAD, TENANT_B) == 4


@pytest.mark.asyncio
async def test_a_campaign_of_another_account_has_no_calling_window_and_no_batch_count():
    cfg = '{"batch_size": 99, "timezone": "Asia/Tokyo"}'
    w = worker_on(OwnedRowConn(TENANT_B, cfg))
    assert await w._get_campaign_calling_config(CAMPAIGN, TENANT_A) is None
    assert await worker_on(OwnedRowConn(TENANT_B, 7))._campaign_inflight_calls(CAMPAIGN, TENANT_A) == 0
    # its own account still reads both
    assert await worker_on(OwnedRowConn(TENANT_B, cfg))._get_campaign_calling_config(CAMPAIGN, TENANT_B) == {
        "batch_size": 99,
        "timezone": "Asia/Tokyo",
    }
    assert await worker_on(OwnedRowConn(TENANT_B, 7))._campaign_inflight_calls(CAMPAIGN, TENANT_B) == 7


def _job(tenant: str = TENANT_A) -> DialerJob:
    return DialerJob(
        job_id=JOB, campaign_id=CAMPAIGN, lead_id=LEAD, tenant_id=tenant, phone_number="+447700900123"
    )


def _harness(conn, batch_size: int = 3) -> DialerWorker:
    """The live-risk harness, but with the campaign lookups running for real."""
    from tests.unit.test_live_risk_dialer import _OPEN_ALWAYS, _worker

    w = _worker(rules=CallingRules(**_OPEN_ALWAYS))

    @asynccontextmanager
    async def acquire():
        yield conn

    w._acquire_db = acquire  # type: ignore[assignment]
    del w._get_campaign_calling_config  # back to the real method
    del w._campaign_inflight_calls
    w._resolve_batch_size = MagicMock(return_value=batch_size)
    return w


@pytest.mark.asyncio
async def test_process_job_hands_the_jobs_tenant_to_every_lookup():
    w = _harness(OwnedRowConn(TENANT_A, None))
    w._get_lead_last_called = AsyncMock(return_value=None)
    w._get_lead_timezone = AsyncMock(return_value=None)
    w._get_lead_attempts_today = AsyncMock(return_value=0)
    await w.process_job(_job())
    w._get_lead_last_called.assert_awaited_once_with(LEAD, TENANT_A)
    w._get_lead_timezone.assert_awaited_once_with(LEAD, TENANT_A)
    w._get_lead_attempts_today.assert_awaited_once_with(LEAD, TENANT_A)


@pytest.mark.asyncio
async def test_a_job_carrying_another_accounts_campaign_is_skipped_before_any_lookup():
    """The job's lead ids are checked against its account; its campaign id is
    checked by the REAL campaign-status read, which names the job's tenant.

    The campaign (running, own calling window, calls in flight) belongs to B,
    the job to A: the status read returns None, the job is SKIPPED as
    ``campaign_not_runnable:missing`` and leaves the queue. Nothing dials, no
    calling window or batch count is read, and the job is not re-queued.
    """
    from app.domain.models.dialer_job import JobStatus
    from tests.unit.test_live_risk_dialer import _OPEN_ALWAYS, _worker

    conn = OwnedRowConn(TENANT_B, "running")
    w = _worker(rules=CallingRules(**_OPEN_ALWAYS))
    del w._get_campaign_status  # the real status read, on B's rows

    @asynccontextmanager
    async def acquire():
        yield conn

    w._acquire_db = acquire  # type: ignore[assignment]
    await w.process_job(_job(TENANT_A))

    ((sql, args),) = conn.calls
    assert "FROM campaigns" in sql and bound_tenants(sql, args) == [TENANT_A]
    w._make_call.assert_not_awaited()
    w._get_campaign_calling_config.assert_not_awaited()
    w._campaign_inflight_calls.assert_not_awaited()
    w._get_lead_last_called.assert_not_awaited()
    w.queue_service.mark_skipped.assert_awaited_once_with(
        JOB, reason="campaign_not_runnable"
    )
    (status_call,) = w._update_job_status.await_args_list
    assert status_call.args[1] == JobStatus.SKIPPED
    assert "campaign_not_runnable:missing" in str(status_call.kwargs.get("error"))
    # not re-queued: nothing but the skip was asked of the queue
    assert [c[0] for c in w.queue_service.method_calls] == ["mark_skipped"]


@pytest.mark.asyncio
async def test_the_same_job_runs_when_the_campaign_is_its_own():
    """Control for the test above: with the account's own campaign the status
    read finds it and the job is dialled."""
    from tests.unit.test_live_risk_dialer import _OPEN_ALWAYS, _worker

    w = _worker(rules=CallingRules(**_OPEN_ALWAYS))
    del w._get_campaign_status

    @asynccontextmanager
    async def acquire():
        yield OwnedRowConn(TENANT_A, "running")

    w._acquire_db = acquire  # type: ignore[assignment]
    await w.process_job(_job(TENANT_A))
    w._make_call.assert_awaited_once()


# ═══════════════════════════════════════════════════════════════════════════
# 2. call_status.record_call_state
# ═══════════════════════════════════════════════════════════════════════════


def _patch_status_conn(monkeypatch, conn):
    @asynccontextmanager
    async def acquire(pool, tenant_id, **kw):
        yield conn

    monkeypatch.setattr(call_status, "acquire_with_tenant", acquire)


@pytest.mark.asyncio
@pytest.mark.parametrize("state", [CallState.IN_CALL, CallState.FAILED, CallState.RINGING])
async def test_record_call_state_names_the_callers_tenant(monkeypatch, state):
    conn = OwnedRowConn(TENANT_A, 1)
    _patch_status_conn(monkeypatch, conn)
    await record_call_state(object(), call_id=CALL, tenant_id=TENANT_A, new_state=state)
    (sql, args) = conn.calls[0]
    assert sql.startswith("UPDATE calls SET")
    assert bound_tenants(sql, args) == [TENANT_A], f"{sql}\n{args}"
    assert args[1] == CALL


@pytest.mark.asyncio
async def test_record_call_state_for_another_accounts_call_changes_nothing(monkeypatch):
    conn = OwnedRowConn(TENANT_B, 1)  # the call id belongs to account B
    _patch_status_conn(monkeypatch, conn)
    emitted = AsyncMock()
    monkeypatch.setattr("app.domain.services.event_emitter.emit_event_via_pool", emitted)
    await record_call_state(object(), call_id=CALL, tenant_id=TENANT_A, new_state=CallState.ENDED)
    update, probe = conn.calls[0], conn.calls[1]
    assert bound_tenants(*update) == [TENANT_A]
    assert probe[0].startswith("SELECT 1 FROM calls WHERE id = $1")
    assert bound_tenants(*probe) == [TENANT_A], "the visibility probe must name the tenant too"
    emitted.assert_not_awaited()  # "row not visible": transition dropped, no event


# ═══════════════════════════════════════════════════════════════════════════
# 3. recording_service
# ═══════════════════════════════════════════════════════════════════════════

PBX_CHANNEL = "talky-out-da0f496d-1234-4a2b-9c3d-abcdef012345"


def _recording_service() -> RecordingService:
    return RecordingService(object(), s3_client=object())


@pytest.mark.asyncio
async def test_pbx_channel_lookup_requires_and_binds_the_tenant():
    conn = OwnedRowConn(TENANT_A, {"id": UUID(CALL)})
    got = await _recording_service()._resolve_call_uuid(PBX_CHANNEL, TENANT_A, conn)
    assert got == UUID(CALL)
    ((sql, args),) = conn.calls
    assert "IS NULL" not in sql.upper(), "an optional tenant lets a missing account through"
    assert bound_tenants(sql, args) == [UUID(TENANT_A)]


@pytest.mark.asyncio
@pytest.mark.parametrize("bad_tenant", [None, "", "not-a-uuid"])
async def test_pbx_channel_lookup_without_an_account_runs_no_query(bad_tenant):
    conn = OwnedRowConn(TENANT_A, {"id": UUID(CALL)})
    assert await _recording_service()._resolve_call_uuid(PBX_CHANNEL, bad_tenant, conn) is None
    assert conn.calls == []


@pytest.mark.asyncio
async def test_pbx_channel_of_another_account_does_not_resolve():
    conn = OwnedRowConn(TENANT_B, {"id": UUID(CALL)})
    assert await _recording_service()._resolve_call_uuid(PBX_CHANNEL, TENANT_A, conn) is None


@pytest.mark.asyncio
async def test_a_real_uuid_call_id_still_resolves_without_a_query():
    conn = OwnedRowConn(TENANT_A, None)
    assert await _recording_service()._resolve_call_uuid(CALL, TENANT_A, conn) == UUID(CALL)
    assert conn.calls == []


def _patch_recording_conn(monkeypatch, conn):
    @asynccontextmanager
    async def acquire(db_pool, call_id, tenant_id, **kw):
        yield conn

    monkeypatch.setattr(recording_service, "_acquire_recording_connection", acquire)


@pytest.mark.asyncio
async def test_recording_url_update_names_the_tenant(monkeypatch):
    conn = OwnedRowConn(TENANT_A, None)
    _patch_recording_conn(monkeypatch, conn)
    await _recording_service()._update_call_recording_url(CALL, TENANT_A, UUID(FEEDBACK))
    ((sql, args),) = conn.calls
    assert sql.startswith("UPDATE calls SET recording_url")
    assert bound_tenants(sql, args) == [UUID(TENANT_A)]
    assert args[1] == UUID(CALL)


@pytest.mark.asyncio
async def test_recording_url_update_for_another_accounts_call_changes_nothing(monkeypatch):
    conn = OwnedRowConn(TENANT_B, None)
    _patch_recording_conn(monkeypatch, conn)
    await _recording_service()._update_call_recording_url(CALL, TENANT_A, UUID(FEEDBACK))
    assert await conn.execute(*conn.calls[0][:1], *conn.calls[0][1]) == "UPDATE 0"


# ═══════════════════════════════════════════════════════════════════════════
# 4. call_feedback_service
# ═══════════════════════════════════════════════════════════════════════════


def _patch_feedback_conn(monkeypatch, conn):
    @asynccontextmanager
    async def acquire(pool, tenant_id, **kw):
        yield conn

    monkeypatch.setattr(call_feedback_service, "acquire_with_tenant", acquire)


def _replace_args(tenant: str = TENANT_A) -> dict:
    stored = call_feedback_service.StoredFeedbackAudio(provider="s3", bucket="b", key="k")
    return dict(
        previous_id=PREVIOUS, feedback_id=FEEDBACK, tenant_id=tenant, call_id=CALL, created_by=USER,
        stored=stored, mime_type="audio/webm", audio_size_bytes=10, audio_sha256="0" * 64,
        duration_seconds=1.0,
    )


@pytest.mark.asyncio
async def test_voice_note_delete_names_the_tenant(monkeypatch):
    conn = OwnedRowConn(TENANT_A, None)
    _patch_feedback_conn(monkeypatch, conn)
    await CallFeedbackRepository(object()).replace(**_replace_args())
    sql, args = conn.calls[0]
    assert sql.startswith("DELETE FROM call_feedback")
    assert bound_tenants(sql, args) == [UUID(TENANT_A)]
    assert args[:2] == (UUID(CALL), UUID(PREVIOUS))


@pytest.mark.asyncio
async def test_voice_note_of_another_account_is_not_deleted_or_replaced(monkeypatch):
    conn = OwnedRowConn(TENANT_B, {"audio_storage_provider": "s3", "audio_bucket": "b", "audio_key": "k"})
    _patch_feedback_conn(monkeypatch, conn)
    assert await CallFeedbackRepository(object()).replace(**_replace_args(TENANT_A)) is None
    assert len(conn.calls) == 1, "nothing was inserted after the refused delete"


@pytest.mark.asyncio
async def test_voice_note_claim_names_the_tenant(monkeypatch):
    conn = OwnedRowConn(TENANT_A, None)
    _patch_feedback_conn(monkeypatch, conn)
    await CallFeedbackRepository(object()).begin_initial_attempt(TENANT_A, FEEDBACK)
    ((sql, args),) = conn.calls
    assert sql.lstrip().startswith("UPDATE call_feedback")
    assert bound_tenants(sql, args) == [UUID(TENANT_A)]
    assert args[0] == UUID(FEEDBACK)


@pytest.mark.asyncio
async def test_voice_note_of_another_account_cannot_be_claimed(monkeypatch):
    conn = OwnedRowConn(TENANT_B, {"id": FEEDBACK})
    _patch_feedback_conn(monkeypatch, conn)
    assert await CallFeedbackRepository(object()).begin_initial_attempt(TENANT_A, FEEDBACK) is None
