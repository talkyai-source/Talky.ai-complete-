"""HTTP behaviour: platform-admin call pause, feedback retry, unquarantine and create cancel."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from uuid import UUID, uuid4

import asyncpg
import pytest

from app.api.v1.dependencies import get_audit_logger, get_db_client, get_db_pool
from app.api.v1.endpoints.admin import base, inbound, media, users
from app.domain.services import call_feedback_service as feedback
from tests.unit.test_route_behaviour_b_fakes import (
    OTHER_WORKSPACE, WORKSPACE, FakePool, account, admin_rules, build_app, call,
)

NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOT_ADMIN = [(None, 401), (account(role="tenant_admin"), 403)]


class Audit:
    def __init__(self):
        self.entries: list[dict] = []
        self.event_id = uuid4()

    async def log(self, **kwargs):
        self.entries.append(kwargs)

    async def lock_transaction(self, _conn):
        return None

    async def log_in_transaction(self, _conn, **kwargs):
        self.entries.append(kwargs)
        return self.event_id


def _admin():
    return account(role="platform_admin", tenant_id=None)


async def _post(router, user, pool, url, audit=None, **kwargs):
    app = build_app(router, user=user, prefix="/api/v1/admin", overrides={
        get_db_client: lambda: SimpleNamespace(pool=pool),
        get_db_pool: lambda: pool,
        get_audit_logger: lambda: audit or Audit(),
    })
    return await call(app, "POST", url, **kwargs)


# ---- 28. POST /admin/calls/pause (toggle) ----------------------------------

PAUSE = "/api/v1/admin/calls/pause"


def _pause_pool(paused_now):
    def written(paused, actor_id, reason):
        return {"outbound_calls_paused": paused, "paused_at": NOW if paused else None,
                "paused_by": actor_id if paused else None, "pause_reason": reason if paused else None}

    current = {"outbound_calls_paused": paused_now, "paused_at": None, "paused_by": None, "pause_reason": None}
    return FakePool(("INSERT INTO platform_runtime_controls", written), ("FROM platform_runtime_controls", current))


@pytest.mark.parametrize("paused_now,action", [(False, "outbound_calls_paused"), (True, "outbound_calls_resumed")])
async def test_pause_toggle_flips_the_saved_state_and_audits_it(paused_now, action):
    user, pool, audit = _admin(), _pause_pool(paused_now), Audit()
    response = await _post(base.router, user, pool, PAUSE, audit)
    assert response.status_code == 200, response.text
    assert response.json()["paused"] is (not paused_now)
    [(_sql, args)] = pool.conn.statements("INSERT INTO platform_runtime_controls")
    assert args[:2] == (not paused_now, user.id)
    [entry] = audit.entries
    assert (entry["action"], entry["actor_id"]) == (action, user.id)


@pytest.mark.parametrize("user,expected", NOT_ADMIN)
async def test_pause_refuses_anyone_but_a_platform_admin(user, expected):
    pool = _pause_pool(False)
    response = await _post(base.router, user, pool, PAUSE)
    assert response.status_code == expected, response.text
    assert pool.conn.log == []


async def test_pause_does_not_write_when_the_current_state_cannot_be_read():
    pool = FakePool(("FROM platform_runtime_controls", asyncpg.PostgresError("synthetic")))
    audit = Audit()
    response = await _post(base.router, _admin(), pool, PAUSE, audit)
    assert response.status_code >= 500
    assert not pool.conn.statements("INSERT INTO") and audit.entries == []


# ---- 29. POST /admin/feedback/{id}/transcription/retry ---------------------

FEEDBACK_ID, CALL_ID = uuid4(), uuid4()


class FeedbackStore:
    """The one feedback row, moved on by the real repository's statements."""

    def __init__(self, status="failed"):
        self.row = {
            "id": FEEDBACK_ID, "tenant_id": UUID(WORKSPACE), "call_id": CALL_ID, "created_by": None,
            "audio_storage_provider": "local", "audio_bucket": None, "audio_key": "synthetic",
            "audio_mime_type": "audio/webm", "audio_size_bytes": 4, "audio_sha256": "0" * 64,
            "duration_seconds": None, "transcript": None, "transcript_status": status,
            "transcript_error": "earlier failure", "transcription_attempts": 1,
            "transcript_provider": "deepgram", "created_at": NOW, "updated_at": NOW,
        }
        self.claimable = True

    def view(self, *_args):
        return dict(self.row)

    def claim(self, *_args):
        if not self.claimable:
            return None
        self.row.update(transcript_status="pending", transcript_error=None,
                        transcription_attempts=self.row["transcription_attempts"] + 1)
        return dict(self.row)

    def done(self, _id, text, *_args):
        self.row.update(transcript_status="done", transcript=text)
        return dict(self.row)

    def failed(self, _id, error, *_args):
        self.row.update(transcript_status="failed", transcript_error=error)
        return dict(self.row)

    def pool(self, actor_id, *, exists=True):
        return FakePool(
            *admin_rules(actor_id),
            ("FROM call_feedback f JOIN calls", self.view if exists else None),
            ("SELECT id, campaign_id FROM calls", {"id": CALL_ID, "campaign_id": None}),
            ("SET transcript_status = 'pending'", self.claim),
            ("transcript_status = 'done'", self.done),
            ("SET transcript_status = 'failed'", self.failed),
            ("FROM call_feedback WHERE", self.view),
        )


@pytest.fixture
def transcriber(monkeypatch):
    state = SimpleNamespace(calls=[], error=None)

    async def read(_self, _row):
        return b"opus"

    async def transcribe(_self, *, audio, mime_type, tenant_id):
        state.calls.append((audio, mime_type, tenant_id))
        if state.error:
            raise state.error
        return SimpleNamespace(text="Synthetic transcript", provider_request_id="req-1", duration_seconds=2.0)

    monkeypatch.setattr(feedback.FeedbackAudioStorage, "read", read)
    monkeypatch.setattr(feedback.DeepgramPrerecordedTranscriber, "transcribe", transcribe)
    return state


def _retry_url(feedback_id=FEEDBACK_ID):
    return f"/api/v1/admin/feedback/{feedback_id}/transcription/retry"


async def test_retry_transcribes_under_the_notes_own_workspace(transcriber):
    user, store, audit = _admin(), FeedbackStore(), Audit()
    pool = store.pool(user.id)
    response = await _post(media.router, user, pool, _retry_url(), audit)
    assert response.status_code == 200, response.text
    assert response.json()["transcript_status"] == "done"
    assert response.json()["transcript"] == "Synthetic transcript"
    assert transcriber.calls == [(b"opus", "audio/webm", WORKSPACE)]
    [(_sql, claim)] = pool.conn.statements("SET transcript_status = 'pending'")
    assert claim[0] == FEEDBACK_ID and claim[2] == UUID(WORKSPACE)
    [entry] = audit.entries
    assert entry["action"] == "feedback_transcription_retried" and str(entry["tenant_id"]) == WORKSPACE


async def test_retry_of_a_finished_note_does_not_pay_the_provider_again(transcriber):
    user, store = _admin(), FeedbackStore(status="done")
    pool = store.pool(user.id)
    response = await _post(media.router, user, pool, _retry_url())
    assert response.status_code == 200, response.text
    assert transcriber.calls == [] and not pool.conn.statements("UPDATE call_feedback")


async def test_retry_while_an_attempt_is_running_is_a_conflict(transcriber):
    user, store = _admin(), FeedbackStore(status="pending")
    store.claimable = False
    response = await _post(media.router, user, store.pool(user.id), _retry_url())
    assert response.status_code == 409, response.text
    assert transcriber.calls == []


async def test_retry_records_a_provider_failure_on_the_note(transcriber):
    transcriber.error = ConnectionError("synthetic-private-provider-detail")
    user, store = _admin(), FeedbackStore()
    response = await _post(media.router, user, store.pool(user.id), _retry_url())
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["transcript_status"], body["retryable"]) == ("failed", True)
    assert body["transcript_error"] == "Transcription failed (ConnectionError)"


async def test_retry_of_an_unknown_note_is_not_found(transcriber):
    user = _admin()
    pool = FeedbackStore().pool(user.id, exists=False)
    response = await _post(media.router, user, pool, _retry_url(uuid4()))
    assert response.status_code == 404
    assert transcriber.calls == [] and not pool.conn.statements("UPDATE call_feedback")


@pytest.mark.parametrize("user,expected", NOT_ADMIN)
async def test_retry_refuses_anyone_but_a_platform_admin(transcriber, user, expected):
    pool = FeedbackStore().pool(str(uuid4()))
    response = await _post(media.router, user, pool, _retry_url())
    assert response.status_code == expected, response.text
    assert pool.conn.log == [] and transcriber.calls == []


# ---- 30. POST /admin/inbound/assignments/{id}/unquarantine -----------------

ASSIGNMENT, CONFIG = str(uuid4()), str(uuid4())
KEY = {"Idempotency-Key": "synthetic-key-0001"}
UNQUARANTINE = f"/api/v1/admin/inbound/assignments/{ASSIGNMENT}/unquarantine"


def _assignment(**changes):
    return {"id": ASSIGNMENT, "config_id": CONFIG, "tenant_id": OTHER_WORKSPACE, "status": "quarantined",
            "status_before_quarantine": "active", "version": 4, "canonical_did": "+12025550147",
            "quarantine_reason": "review", **changes}


def _inbound_pool(actor_id, row, *extra):
    def updated(_id, status, _actor, _version):
        return {**row, "status": status, "version": row["version"] + 1, "quarantine_reason": None}

    return FakePool(
        *extra, *admin_rules(actor_id),
        ("INSERT INTO inbound_operation_idempotency", {"id": uuid4()}),
        ("SELECT config_id FROM inbound_did_assignments", {"config_id": CONFIG} if row else None),
        ("FROM inbound_campaign_configs", {"id": CONFIG}),
        ("SELECT * FROM inbound_did_assignments", row),
        ("UPDATE inbound_did_assignments", updated if row else None),
    )


def _unq_body(version=4):
    return {"expected_version": version, "reason": "Cleared after review"}


async def test_unquarantine_restores_the_earlier_status_and_audits_the_owner():
    user = _admin()
    pool = _inbound_pool(user.id, _assignment())
    response = await _post(inbound.router, user, pool, UNQUARANTINE, json=_unq_body(), headers=KEY)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["status"], body["version"], body["quarantine_reason"]) == ("active", 5, None)
    assert body["masked_did"].endswith("0147") and "+12025550147" not in response.text
    [(_sql, args)] = pool.conn.statements("UPDATE inbound_did_assignments")
    assert args == (ASSIGNMENT, "active", user.id, 4)
    [(_sql, audited)] = pool.conn.statements("INSERT INTO inbound_audit_events")
    assert audited[1] == "inbound_assignment_unquarantined"
    assert OTHER_WORKSPACE in audited[9]
    assert pool.conn.statements("UPDATE inbound_operation_idempotency")


async def test_unquarantine_repeated_with_the_same_key_replays_without_writing():
    from app.domain.services.inbound_campaign_service import _stable_hash

    user = _admin()
    saved = {"request_hash": _stable_hash({"expected_version": 4, "reason": "Cleared after review"}),
             "response_body": {"id": ASSIGNMENT, "status": "active", "version": 5}, "status_code": 200}
    pool = _inbound_pool(
        user.id, _assignment(),
        ("INSERT INTO inbound_operation_idempotency", None),
        ("FROM inbound_operation_idempotency", saved),
    )
    response = await _post(inbound.router, user, pool, UNQUARANTINE, json=_unq_body(), headers=KEY)
    assert response.status_code == 200, response.text
    assert response.json()["idempotent_replay"] is True
    assert not pool.conn.statements("UPDATE inbound_did_assignments")


@pytest.mark.parametrize("row,version,expected", [
    (None, 4, 404),
    (_assignment(), 3, 409),
    (_assignment(status="active"), 4, 409),
])
async def test_unquarantine_refuses_missing_stale_or_unquarantined_assignments(row, version, expected):
    user = _admin()
    pool = _inbound_pool(user.id, row)
    response = await _post(inbound.router, user, pool, UNQUARANTINE, json=_unq_body(version), headers=KEY)
    assert response.status_code == expected, response.text
    assert not pool.conn.statements("UPDATE inbound_did_assignments")


@pytest.mark.parametrize("user,expected", NOT_ADMIN)
async def test_unquarantine_refuses_anyone_but_a_platform_admin(user, expected):
    pool = _inbound_pool(str(uuid4()), _assignment())
    response = await _post(inbound.router, user, pool, UNQUARANTINE, json=_unq_body(), headers=KEY)
    assert response.status_code == expected, response.text
    assert pool.conn.log == []


# ---- 35. POST /admin/users/create-requests/{id}/cancel ---------------------

REQUEST_ID = uuid4()
CANCEL = f"/api/v1/admin/users/create-requests/{REQUEST_ID}/cancel"


async def test_cancel_retires_an_unrecorded_create_request():
    user, audit = _admin(), Audit()
    pool = FakePool(*admin_rules(user.id))
    response = await _post(users.router, user, pool, CANCEL, audit)
    assert response.status_code == 200, response.text
    body = response.json()
    assert (body["state"], body["audit_event_id"]) == ("cancelled", str(audit.event_id))
    [entry] = audit.entries
    assert entry["action"] == "user_create_cancelled" and entry["actor_id"] == user.id
    assert entry["metadata"] == {"user_create_request_id": str(REQUEST_ID)}
    # The receipt lookup is bound to this operator: nobody else's request is visible.
    [(_sql, args)] = pool.conn.statements("FROM audit_logs")
    assert args == (user.id, str(REQUEST_ID))


async def test_cancel_repeated_returns_the_first_receipt_without_a_second_entry():
    user, audit, event = _admin(), Audit(), uuid4()
    row = {"event_id": event, "resource_id": None, "action": "user_create_cancelled", "metadata": {}}
    response = await _post(users.router, user, FakePool(*admin_rules(user.id), ("FROM audit_logs", row)), CANCEL, audit)
    assert response.status_code == 200, response.text
    assert (response.json()["state"], response.json()["audit_event_id"]) == ("cancelled", str(event))
    assert audit.entries == []


@pytest.mark.parametrize("user,expected", NOT_ADMIN)
async def test_cancel_refuses_anyone_but_a_platform_admin(user, expected):
    pool, audit = FakePool(), Audit()
    response = await _post(users.router, user, pool, CANCEL, audit)
    assert response.status_code == expected, response.text
    assert pool.conn.log == [] and audit.entries == []


async def test_cancel_by_a_demoted_admin_writes_nothing():
    user, audit = _admin(), Audit()
    response = await _post(users.router, user, FakePool(*admin_rules(user.id, role="user")), CANCEL, audit)
    assert response.status_code == 403, response.text
    assert audit.entries == []
