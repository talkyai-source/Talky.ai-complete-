"""HTTP behaviour: retry a voice-note transcription, redial, deflect a call."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID

import fakeredis.aioredis
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.dependencies import CurrentUser, get_current_user, get_db_client
from app.api.v1.endpoints import telephony_bridge
from app.api.v1.endpoints.call_feedback import router as feedback_router
from app.api.v1.endpoints.calls import router as calls_router
from app.core import jwt_security
from app.core.jwt_security import encode_access_token
from app.core.security.api_security import rate_limit_dependency
from app.core.security.rbac import reset_rbac_seeding_probe_cache
from app.core.tenant_middleware import TenantMiddleware
from app.domain.services import call_feedback_service, call_redial_service
from app.domain.services.queue_service import DialerQueueService

from tests.unit.test_route_behaviour_a_support import FakePool

TENANT = "11111111-1111-1111-1111-111111111111"
OTHER_TENANT = "99999999-9999-9999-9999-999999999999"
USER = "22222222-2222-2222-2222-222222222222"
CALL = "33333333-3333-3333-3333-333333333333"
FEEDBACK = "55555555-5555-5555-5555-555555555555"
CAMPAIGN = "66666666-6666-6666-6666-666666666666"
LEAD = "77777777-7777-7777-7777-777777777777"
NOW = datetime(2026, 1, 5, 12, 0, tzinfo=timezone.utc)


def _person(role="tenant_admin", tenant_id=TENANT):
    return CurrentUser(id=USER, email="person@example.com", tenant_id=tenant_id, role=role)


def _client(router, pool, user):
    app = FastAPI()
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_db_client] = lambda: SimpleNamespace(pool=pool)
    app.dependency_overrides[rate_limit_dependency] = lambda: None
    if user is not None:
        app.dependency_overrides[get_current_user] = lambda: user
    return TestClient(app, raise_server_exceptions=False)


# -- POST /calls/{call_id}/feedback/transcription/retry -----------------------

def _note(*, owner=TENANT, status="failed", in_progress=False):
    row = {
        "id": UUID(FEEDBACK), "call_id": UUID(CALL), "tenant_id": UUID(owner),
        "audio_mime_type": "audio/webm", "audio_size_bytes": 12, "duration_seconds": 3.0,
        "transcript": None, "transcript_status": status, "transcript_error": "earlier failure",
        "transcription_attempts": 1, "created_at": NOW, "updated_at": NOW,
    }

    def handler(kind, sql, args):
        if "SELECT id, campaign_id FROM calls" in sql:
            if args == (UUID(CALL), row["tenant_id"]):
                return {"id": args[0], "campaign_id": None}
            return None
        if "FROM call_feedback WHERE call_id = $1 AND tenant_id = $2" in sql:
            return dict(row) if args == (row["call_id"], row["tenant_id"]) else None
        if "transcription_attempts = transcription_attempts + 1" in sql:
            assert args[0] == row["id"] and args[2] == row["tenant_id"]
            if in_progress:
                return None
            row.update(transcript_status="pending", transcript_error=None,
                       transcription_attempts=row["transcription_attempts"] + 1)
            return dict(row)
        if "SET transcript = $2" in sql:
            assert args[5] == row["tenant_id"] and args[4] == row["transcription_attempts"]
            row.update(transcript=args[1], transcript_status="done")
            return dict(row)
        if "SET transcript_status = 'failed'" in sql:
            assert args[3] == row["tenant_id"]
            row.update(transcript_status="failed", transcript_error=args[1])
            return dict(row)
        return None

    return row, FakePool(handler)


@pytest.fixture
def speech(monkeypatch):
    """Replace the audio store and the speech provider only."""
    edge = SimpleNamespace(sent=[], error=None)

    async def read(self, feedback):
        return b"example-audio"

    async def transcribe(self, *, audio, mime_type, tenant_id):
        edge.sent.append((audio, mime_type, tenant_id))
        if edge.error:
            raise edge.error
        return call_feedback_service.PrerecordedTranscript(
            text="Caller asked for a callback.",
            provider_request_id="req-1",
            duration_seconds=3.0,
        )

    monkeypatch.setattr(call_feedback_service.FeedbackAudioStorage, "read", read)
    monkeypatch.setattr(
        call_feedback_service.DeepgramPrerecordedTranscriber, "transcribe", transcribe
    )
    return edge


def _retry(pool, user):
    return _client(feedback_router, pool, user).post(
        f"/api/v1/calls/{CALL}/feedback/transcription/retry"
    )


def test_retry_transcribes_the_stored_audio_and_saves_the_text(speech):
    row, pool = _note()
    response = _retry(pool, _person())

    assert response.status_code == 200
    body = response.json()
    assert body["transcript"] == "Caller asked for a callback."
    assert body["transcript_status"] == "done"
    assert body["transcription_attempts"] == 2
    assert body["retryable"] is False
    assert speech.sent == [(b"example-audio", "audio/webm", TENANT)]
    assert row["transcript_status"] == "done"


def test_a_provider_failure_leaves_a_retryable_note(speech):
    speech.error = RuntimeError("provider detail that must not be shown")
    row, pool = _note()
    response = _retry(pool, _person())

    assert response.status_code == 200
    assert response.json()["transcript_status"] == "failed"
    assert response.json()["retryable"] is True
    assert row["transcript_error"] == "Transcription failed (RuntimeError)"


def test_a_retry_already_running_is_refused(speech):
    _, pool = _note(status="pending", in_progress=True)

    assert _retry(pool, _person()).status_code == 409
    assert speech.sent == []


@pytest.mark.parametrize(
    "user, status",
    [(None, 401), (_person(role="readonly"), 403), (_person(role="billing_user"), 403)],
)
def test_retry_is_refused_without_the_right(speech, user, status):
    _, pool = _note()

    assert _retry(pool, user).status_code == status
    assert pool.statements == [] and speech.sent == []


def test_another_workspaces_call_note_is_not_found(speech):
    row, pool = _note(owner=OTHER_TENANT)
    response = _retry(pool, _person())

    assert response.status_code == 404
    assert response.json() == {"detail": "Call not found"}
    assert row["transcript_status"] == "failed" and speech.sent == []


# -- POST /calls/{call_id}/redial ---------------------------------------------

def _redial_world(*, owner=TENANT, call_status="completed", listed=False):
    call = {
        "id": CALL, "status": call_status, "direction": "outbound", "outcome": "no_answer",
        "original_phone": "+12025550123", "campaign_id": CAMPAIGN, "lead_id": LEAD,
        "phone_number": "+12025550123", "lead_status": "called", "do_not_call": False,
        "first_name": "Sample", "last_name": "Contact", "custom_fields": {},
        "campaign_status": "running", "campaign_direction": "outbound",
        "calling_config": {}, "calling_rules": {},
    }
    jobs: dict[str, dict] = {}

    def handler(kind, sql, args):
        if "FROM calls c JOIN leads l" in sql:
            return dict(call) if args == (CALL, owner) else None
        if "SELECT id,status,scheduled_at,phone_number FROM dialer_jobs" in sql:
            job = jobs.get(args[0])
            return dict(job) if job and job["tenant_id"] == args[1] else None
        if "SELECT EXISTS" in sql:
            return False
        if "FROM dnc_entries" in sql:
            return {"found": 1} if listed else None
        if "INSERT INTO dialer_jobs" in sql:
            job_id, tenant_id, campaign_id, lead_id, phone, scheduled_at = args
            jobs.setdefault(job_id, {
                "id": job_id, "tenant_id": tenant_id, "campaign_id": campaign_id,
                "lead_id": lead_id, "phone_number": phone, "status": "pending",
                "scheduled_at": scheduled_at,
            })
        if "UPDATE dialer_jobs SET status='queued'" in sql:
            jobs[args[0]]["status"] = "queued"
            return "queued"
        return None

    return jobs, FakePool(handler)


@pytest.fixture
def queue(monkeypatch):
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    service = DialerQueueService(redis_client=redis)
    service._initialized = True
    scheduled = []
    real_schedule = service.schedule_job_once

    async def schedule(job, *, idempotency_key):
        accepted = await real_schedule(job, idempotency_key=idempotency_key)
        # Read back on the same event loop that wrote it.
        scheduled[:] = [
            json.loads(item) for item in await redis.zrange(service.SCHEDULED_ZSET, 0, -1)
        ]
        return accepted

    service.schedule_job_once = schedule
    service.scheduled = scheduled
    monkeypatch.setattr(
        "app.core.container.get_container",
        lambda: SimpleNamespace(is_initialized=False, queue_service=service),
    )

    async def ready(*args, **kwargs):
        return {"ready": True, "reason_code": "ready", "reason": None,
                "caller_id": "+12025550100", "trunk_id": "trunk-example"}

    monkeypatch.setattr(call_redial_service, "evaluate_outbound_readiness", ready)
    monkeypatch.delenv("CONTACT_PERMISSION_DIAL_GATE", raising=False)
    return service


def _redial(pool, user):
    return _client(calls_router, pool, user).post(f"/api/v1/calls/{CALL}/redial")


def test_redial_saves_one_job_and_hands_it_to_the_queue_once(queue):
    jobs, pool = _redial_world()

    first = _redial(pool, _person())
    second = _redial(pool, _person())

    assert first.status_code == 202, first.text
    job_id = call_redial_service.redial_job_id(CALL)
    assert first.json()["job_id"] == job_id
    assert first.json()["status"] == "queued"
    assert second.status_code == 202
    assert second.json()["message"] == "This redial request already exists."
    assert list(jobs) == [job_id]
    assert (jobs[job_id]["tenant_id"], jobs[job_id]["lead_id"]) == (TENANT, LEAD)
    assert len(pool.matching("INSERT INTO dialer_jobs")) == 1
    assert [
        (item["job_id"], item["tenant_id"], item["phone_number"]) for item in queue.scheduled
    ] == [(job_id, TENANT, "+12025550123")]


@pytest.mark.parametrize(
    "user, status",
    [(None, 401), (_person(role="readonly"), 403), (_person(role="billing_user"), 403)],
)
def test_redial_is_refused_without_the_right(queue, user, status):
    jobs, pool = _redial_world()

    assert _redial(pool, user).status_code == status
    assert jobs == {} and pool.statements == [] and queue.scheduled == []


def test_another_workspaces_call_cannot_be_redialled(queue):
    jobs, pool = _redial_world(owner=OTHER_TENANT)
    response = _redial(pool, _person())

    assert response.status_code == 404
    assert response.json()["detail"]["code"] == "call_not_available"
    assert jobs == {} and queue.scheduled == []


@pytest.mark.parametrize(
    "world, code",
    [({"listed": True}, "do_not_call"), ({"call_status": "answered"}, "call_not_finished")],
)
def test_redial_is_blocked_for_a_listed_number_or_a_live_call(queue, world, code):
    jobs, pool = _redial_world(**world)
    response = _redial(pool, _person())

    assert response.status_code == 409
    assert response.json()["detail"]["code"] == code
    assert jobs == {} and queue.scheduled == []


# -- POST /sip/telephony/transfer/deflect -------------------------------------

PBX_CALL = "pbx-call-0001"
DESTINATION = "sip:agent@pbx.example.com"
DEFLECT = "/api/v1/sip/telephony/transfer/deflect"


class _Adapter:
    name = "freeswitch"

    def __init__(self):
        self.connected, self.transfers = True, []

    async def transfer(self, call_id, destination, mode, **kwargs):
        self.transfers.append((call_id, destination, mode, kwargs))
        return {"status": "success", "call_id": call_id}


@pytest.fixture
def telephony(monkeypatch):
    reset_rbac_seeding_probe_cache()
    # The environment may hold no key; the settings are read once per process.
    monkeypatch.setattr(jwt_security, "_require_secret", lambda: "synthetic-" * 6)
    world = SimpleNamespace(owner=TENANT, grants=["calls:delete"], session=True, adapter=_Adapter())

    def handler(kind, sql, args):
        if "requires_verification" in sql:
            if not world.session:
                return None
            return {"id": "session-1", "user_id": USER, "mfa_verified": False}
        if "FROM user_profiles up LEFT JOIN tenants" in sql:
            return {
                "id": USER, "email": "person@example.com", "name": "Sample",
                "profile_role": "user", "tenant_id": TENANT, "is_active": True,
                "is_verified": True, "business_name": None, "minutes_allocated": 0,
                "minutes_used": 0, "membership_status": "active",
                "membership_role": "tenant_admin",
            }
        if "FROM user_permissions" in sql:
            return [{"name": name} for name in world.grants]
        if "SELECT tenant_id FROM calls" in sql:
            return {"tenant_id": world.owner} if args == (PBX_CALL, world.owner) else None
        if "direction, provider" in sql and "FROM calls" in sql:
            return {"id": CALL, "tenant_id": world.owner, "talklee_call_id": None,
                    "direction": "outbound"}
        return None

    world.pool = FakePool(handler)
    container = SimpleNamespace(is_initialized=True, db_pool=world.pool, redis=None)
    monkeypatch.setattr("app.core.container.get_container", lambda: container)

    async def account_access(conn, tenant_id):
        return None

    monkeypatch.setattr(
        "app.core.security.principal._require_formal_account_access", account_access
    )
    monkeypatch.delenv("INTERNAL_SERVICE_TOKEN", raising=False)
    monkeypatch.setattr(telephony_bridge, "_adapter", world.adapter)
    yield world
    reset_rbac_seeding_probe_cache()


def _deflect(*, signed_in=True, key="deflect-key-0001", **overrides):
    app = FastAPI()
    app.add_middleware(TenantMiddleware)
    app.include_router(telephony_bridge.router, prefix="/api/v1")
    headers = {"Idempotency-Key": key} if key else {}
    if signed_in:
        token = encode_access_token(
            user_id=USER, email="person@example.com", role="tenant_admin",
            tenant_id=TENANT, session_id="session-1",
        )
        headers["Authorization"] = f"Bearer {token}"
    body = {"call_id": PBX_CALL, "destination": DESTINATION, **overrides}
    return TestClient(app, raise_server_exceptions=False).post(DEFLECT, json=body, headers=headers)


def test_deflect_passes_the_checked_destination_to_the_phone_system(telephony):
    response = _deflect()

    assert response.status_code == 200, response.text
    assert response.json() == {"status": "success", "call_id": PBX_CALL}
    assert telephony.adapter.transfers == [(PBX_CALL, DESTINATION, "deflect", {})]
    assert telephony.pool.matching("SELECT tenant_id FROM calls")[0][2] == (PBX_CALL, TENANT)


def test_deflect_needs_a_sign_in(telephony):
    assert _deflect(signed_in=False).status_code == 401
    assert telephony.adapter.transfers == []


def test_deflect_needs_the_call_control_permission(telephony):
    telephony.grants = ["calls:read"]
    response = _deflect()

    assert response.status_code == 403
    assert response.json()["detail"]["required"] == "calls:delete"
    assert telephony.adapter.transfers == []


def test_deflect_refuses_an_ended_session(telephony):
    telephony.session = False

    assert _deflect().status_code == 401
    assert telephony.adapter.transfers == []


def test_another_workspaces_live_call_cannot_be_deflected(telephony):
    telephony.owner = OTHER_TENANT
    response = _deflect()

    assert response.status_code == 403
    assert response.json()["detail"]["error"] == "call_not_owned"
    assert telephony.adapter.transfers == []


@pytest.mark.parametrize(
    "overrides",
    [
        {"mode": "blind"},
        {"destination": "+12025550123"},
        {"destination": "sip:a@b.example.com\r\nx: y"},
    ],
)
def test_deflect_refuses_a_wrong_mode_or_destination(telephony, overrides):
    assert _deflect(**overrides).status_code == 422
    assert telephony.adapter.transfers == []


def test_deflect_needs_a_request_key(telephony):
    assert _deflect(key=None).status_code == 400
    assert telephony.adapter.transfers == []


def test_deflect_reports_a_disconnected_phone_system(telephony):
    telephony.adapter.connected = False
    response = _deflect()

    assert response.status_code == 400
    assert response.json() == {"detail": "Telephony adapter not connected"}
    assert telephony.adapter.transfers == []
