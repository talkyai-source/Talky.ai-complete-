"""Rules of the one thing an emergency session opens: resetting a colleague's second sign-in step.

No database here; the whole path with real rows is in tests/integration/test_second_step_reset_pg.py.
"""
import hashlib
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import pytest

from app.core.security import emergency_access as module
from app.core.security import second_step_reset as reset
from tests.unit.test_emergency_access_authorization import Pool, State, approve

ASKER, SUBJECT = uuid4(), uuid4()
ACCESS = ["second_step_reset"]


def _team(monkeypatch, others, staff=(ASKER, SUBJECT)):
    """``others``: how many platform admins besides these two could approve."""
    class Conn:
        async def fetchval(self, sql, *args):
            assert args == (ASKER, SUBJECT)  # neither may be counted as an approver
            return others

    @asynccontextmanager
    async def acquire(pool, tenant_id):
        yield Conn()

    async def is_staff(conn, user_id):
        return {"id": str(user_id)} if user_id in staff else None

    monkeypatch.setattr(reset, "acquire_with_tenant", acquire)
    monkeypatch.setattr(reset, "_staff", is_staff)


def _plan(access=ACCESS, subject=SUBJECT, scenario="platform_admin_lockout"):
    return reset.plan_reset_request(None, scenario, ASKER, access, subject)


@pytest.mark.parametrize("others,needed", [(1, 1), (2, 2), (3, 2)])
async def test_two_approvals_when_two_people_can_give_them(monkeypatch, others, needed):
    _team(monkeypatch, others)
    assert await _plan() == ([f"second_step_reset:{SUBJECT}"], needed)


async def test_refused_when_nobody_could_approve(monkeypatch):
    _team(monkeypatch, 0)
    with pytest.raises(reset.ResetRefused, match="could approve"):
        await _plan()


@pytest.mark.parametrize("change", [
    {"subject": ASKER}, {"subject": None}, {"access": ["users:read"]}, {"access": ACCESS + ["users:read"]},
    {"access": [f"second_step_reset:{SUBJECT}"]}, {"scenario": "security_incident"}, {"subject": uuid4()},
])
async def test_who_may_not_ask_or_be_named(monkeypatch, change):
    _team(monkeypatch, 2)
    with pytest.raises(reset.ResetRefused):
        await _plan(**change)


async def test_only_a_platform_admin_may_ask(monkeypatch):
    _team(monkeypatch, 2, staff=(SUBJECT,))
    with pytest.raises(reset.ResetRefused) as refused:
        await _plan()
    assert refused.value.status_code == 403


def test_only_a_lockout_request_in_the_stored_form_opens_anything():
    stored = [f"second_step_reset:{SUBJECT}"]
    assert module.reset_subject("platform_admin_lockout", stored) == SUBJECT
    assert module.public_access("platform_admin_lockout", stored) == ACCESS
    # Free text of another reason type is only a record, whatever it says.
    assert module.reset_subject("security_incident", stored) is None
    for access in (["second_step_reset"], ["second_step_reset:nobody"], stored * 2, ["users:read"]):
        assert module.reset_subject("platform_admin_lockout", access) is None


async def test_the_named_colleague_cannot_approve_their_own_reset(monkeypatch):
    monkeypatch.setattr(module, "decrypt_totp_secret", lambda enc: "".join(["JBSWY3DP", "EHPK3PXP"]))
    state = State(approvers_required=1)
    state.row.update(scenario="platform_admin_lockout", requested_access=[f"second_step_reset:{SUBJECT}"])
    with pytest.raises(ValueError, match="your own second sign-in step"):
        await approve(module.EmergencyAccess(Pool(state)), state, SUBJECT)
    assert state.row["approvals"] == [] and state.row["status"] == "pending"


TOKEN = "synthetic-session-value"


def _row(**change):
    return {
        "requestor_id": ASKER, "scenario": "platform_admin_lockout",
        "requested_access": [f"second_step_reset:{SUBJECT}"], "status": "used",
        "session_token_hash": hashlib.sha256(TOKEN.encode()).hexdigest(), "session_terminated_at": None,
        "expires_at": datetime.now(timezone.utc) + timedelta(hours=1), "approvers_required": 1,
        "approvals": [{"approver_id": str(uuid4()), "method": "totp", "verification": "totp_step_up"}],
        **change,
    }


def test_the_person_who_asked_may_use_a_live_session():
    assert reset._check_session(_row(), str(ASKER), TOKEN) == SUBJECT


@pytest.mark.parametrize("status,change,actor,token", [
    (404, None, ASKER, TOKEN),
    (403, {}, SUBJECT, TOKEN),
    (403, {}, uuid4(), TOKEN),
    (403, {}, ASKER, "another token"),
    (409, {"scenario": "security_incident"}, ASKER, TOKEN),
    (409, {"status": "approved", "session_token_hash": None}, ASKER, TOKEN),
    (409, {"session_terminated_at": datetime.now(timezone.utc)}, ASKER, TOKEN),
    (409, {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)}, ASKER, TOKEN),
    (409, {"approvers_required": 2}, ASKER, TOKEN),
    (409, {"approvals": [{"approver_id": str(SUBJECT), "method": "totp", "verification": "totp_step_up"}]}, ASKER, TOKEN),
    (409, {"requestor_id": SUBJECT}, SUBJECT, TOKEN),
])
def test_who_may_not_use_the_session(status, change, actor, token):
    with pytest.raises(reset.ResetRefused) as refused:
        reset._check_session(None if change is None else _row(**change), str(actor), token)
    assert refused.value.status_code == status
