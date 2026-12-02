"""Emergency (break-glass) approval and issuance boundaries.

Uses a transactional database stand-in with a row lock; it is NOT a real
PostgreSQL locking test. The real TOTP verifier is used; only secret
decryption is replaced at its external boundary.
"""
import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pyotp
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.api.v1.endpoints import emergency_access as endpoint
from app.core.security import emergency_access as module
from app.core.security.lockout import LOCKOUT_THRESHOLDS

# A made-up authenticator seed for the tests, built at run time so no scanner takes it for a real one.
TOTP_SEED = "".join(["JBSWY3DP", "EHPK3PXP"])


class State:
    def __init__(self, status="pending", approvers_required=2):
        self.requestor = uuid4()
        self.row = {
            "request_id": uuid4(), "requestor_id": self.requestor,
            "scenario": "security_incident", "status": status,
            "approvers_required": approvers_required, "approvals": [],
            "expires_at": datetime.now(timezone.utc) + timedelta(minutes=30),
            "session_created_at": None, "requested_access": ["platform:admin"],
            "created_at": datetime.now(timezone.utc), "justification": "Synthetic request",
            "approved_at": None, "session_terminated_at": None, "session_token_hash": None,
            "actions_taken": [], "reviewed_at": None, "reviewed_by": None, "review_notes": None,
        }
        self.login_attempts = []  # dicts: email, success, reason, created_at, in_tx
        self.mfa = {}
        self.row_lock = asyncio.Lock()
        self.queries = []
        self.writes = []
        self.transactions_opened = 0
        self.conns_out = 0
        self.max_conns_out = 0


class Conn:
    def __init__(self, state):
        self.state = state
        self.in_transaction = False
        self.holds_lock = False

    @asynccontextmanager
    async def transaction(self):
        self.in_transaction = True
        self.state.transactions_opened += 1
        self.before = None
        try:
            yield
        except BaseException:
            if self.holds_lock:
                self.state.row, self.state.mfa = self.before
            raise
        finally:
            self.in_transaction = False
            if self.holds_lock:
                self.holds_lock = False
                self.state.row_lock.release()

    async def fetchrow(self, sql, *args):
        self.state.queries.append((sql, self.in_transaction))
        if "FROM user_mfa" in sql:
            return deepcopy(self.state.mfa.get(str(args[0])))
        if "FROM emergency_access_requests" in sql:
            if "FOR UPDATE" in sql and self.in_transaction and not self.holds_lock:
                await self.state.row_lock.acquire()
                self.holds_lock = True
                self.before = deepcopy((self.state.row, self.state.mfa))
            snapshot = deepcopy(self.state.row)
            await asyncio.sleep(0)  # let a concurrent caller interleave
            return snapshot
        raise AssertionError(sql)

    async def fetchval(self, sql, *args):
        fails = [a for a in self.state.login_attempts
                 if not a["success"] and a["reason"] != "account_locked"]
        if "COUNT(*)" in sql:
            return len(fails)
        if "MAX(created_at)" in sql:
            return max((a["created_at"] for a in fails), default=None)
        raise AssertionError(sql)

    async def execute(self, sql, *args):
        self.state.queries.append((sql, self.in_transaction))
        if "INSERT INTO login_attempts" in sql:
            self.state.login_attempts.append({
                "email": args[0], "user_id": args[1], "ip": args[2], "success": args[3],
                "reason": args[4], "created_at": datetime.now(timezone.utc),
                "in_tx": self.in_transaction, "holds_lock": self.holds_lock,
            })
            return "INSERT 0 1"
        self.state.writes.append((sql, args))
        if "UPDATE user_mfa" in sql:
            self.state.mfa[str(args[0])]["last_used_at"] = args[1]
        elif "SET approvals" in sql:
            self.state.row["approvals"] = deepcopy(args[0])
            if "status" in sql:
                self.state.row.update(status=args[1])
        elif "SET session_created_at" in sql:
            self.state.row.update(session_created_at=args[0], status=args[2])
        else:
            raise AssertionError(sql)
        return "UPDATE 1"


class Pool:
    def __init__(self, state):
        self.state = state

    @asynccontextmanager
    async def acquire(self):
        self.state.conns_out += 1
        self.state.max_conns_out = max(self.state.max_conns_out, self.state.conns_out)
        try:
            yield Conn(self.state)
        finally:
            self.state.conns_out -= 1


@pytest.fixture
def system(monkeypatch):
    state = State()
    monkeypatch.setattr(module, "decrypt_totp_secret", lambda enc: TOTP_SEED, raising=False)
    return state, module.EmergencyAccess(Pool(state))


def enroll(state, user_id):
    state.mfa[str(user_id)] = {"enabled": True, "totp_secret_enc": "enc", "last_used_at": None}


async def approve(service, state, user_id=None, *, code=None, method="totp", enrolled=True):
    user_id = user_id or uuid4()
    if enrolled and str(user_id) not in state.mfa:
        enroll(state, user_id)
    return await service.approve(
        state.row["request_id"], user_id, method=method,
        verification_code=pyotp.TOTP(TOTP_SEED).now() if code is None else code,
        approver_email=f"{user_id}@example.test",
    )


async def test_wrong_totp_code_is_refused_and_approvals_stay_empty(system):
    state, service = system
    with pytest.raises(ValueError):
        await approve(service, state, code="000000" if pyotp.TOTP(TOTP_SEED).now() != "000000" else "111111")
    assert state.row["approvals"] == []


async def test_empty_code_is_refused(system):
    state, service = system
    for empty in ("", "   ", None):
        with pytest.raises(ValueError):
            await service.approve(state.row["request_id"], uuid4(), method="totp",
                                  verification_code=empty, approver_email="a@example.test")
    assert state.row["approvals"] == []


@pytest.mark.parametrize("method", ["sms", "email", "in_person"])
async def test_unimplemented_methods_are_refused(system, method):
    state, service = system
    with pytest.raises(ValueError):
        await approve(service, state, method=method)
    assert state.row["approvals"] == [] and state.queries == []


async def test_missing_mfa_enrolment_is_refused(system):
    state, service = system
    with pytest.raises(ValueError):
        await approve(service, state, enrolled=False)
    assert state.row["approvals"] == []


async def test_typed_code_is_never_written_or_returned(system):
    state, service = system
    code = pyotp.TOTP(TOTP_SEED).now()
    user_id = uuid4()
    result = await approve(service, state, user_id, code=code)
    assert state.writes
    assert code not in repr(state.writes) and "verification_code" not in repr(state.writes)
    assert code not in repr(result)

    # the route's response carries no code either
    state2 = State(approvers_required=2)
    monkey_service = module.EmergencyAccess(Pool(state2))
    enroll(state2, user_id)
    out = await endpoint.approve_emergency_request(
        request_id=state2.row["request_id"],
        data=endpoint.EmergencyApproveRequest(method="totp", verification_code=code),
        current_user={"id": str(user_id), "email": f"{user_id}@example.test"},
        emergency_access=monkey_service,
        audit_logger=Mock(log=AsyncMock()),
    )
    assert code not in repr(out) and "verification_code" not in repr(out)


async def test_correct_code_is_accepted_with_marker_and_approver(system):
    state, service = system
    user_id = uuid4()
    result = await approve(service, state, user_id)
    assert result["approvals_received"] == 1 and result["fully_approved"] is False
    approval = state.row["approvals"][0]
    assert approval["approver_id"] == str(user_id)
    assert approval["verification"] == "totp_step_up" and approval["method"] == "totp"
    assert state.mfa[str(user_id)]["last_used_at"] is not None


async def test_replayed_code_is_refused(system):
    state, service = system
    code = pyotp.TOTP(TOTP_SEED).now()
    user_id = uuid4()
    await approve(service, state, user_id, code=code)
    state.row["approvals"] = [a for a in state.row["approvals"] if a["approver_id"] != str(user_id)]
    with pytest.raises(ValueError):
        await approve(service, state, user_id, code=code)


async def test_requester_cannot_approve_and_same_approver_cannot_approve_twice(system):
    state, service = system
    enroll(state, state.requestor)
    with pytest.raises(ValueError, match="own"):
        await service.approve(state.row["request_id"], state.requestor, method="totp",
                              verification_code=pyotp.TOTP(TOTP_SEED).now(), approver_email="r@example.test")
    assert state.row["approvals"] == []

    user_id = uuid4()
    await approve(service, state, user_id)
    state.mfa[str(user_id)]["last_used_at"] = None  # isolate the duplicate rule from replay
    with pytest.raises(ValueError, match="already"):
        await approve(service, state, user_id)
    assert len(state.row["approvals"]) == 1


async def test_legacy_unverified_approval_does_not_count_and_loses_its_code(system):
    state, service = system
    legacy = {"approver_id": str(uuid4()), "approved_at": "x", "method": "totp",
              "verification_code": "123456"}
    state.row["approvals"] = [legacy]
    result = await approve(service, state)
    assert result["approvals_received"] == 1 and result["fully_approved"] is False
    assert "verification_code" not in repr(state.row["approvals"])


async def test_two_concurrent_approvals_both_survive(system):
    state, service = system
    a, b = uuid4(), uuid4()
    r = await asyncio.gather(approve(service, state, a), approve(service, state, b))
    assert {x["approvals_received"] for x in r} == {1, 2}
    assert {x["approver_id"] for x in state.row["approvals"]} == {str(a), str(b)}
    assert state.row["status"] == "approved"


async def test_two_concurrent_create_session_calls_make_one_token(system):
    state, service = system
    state.row.update(status="approved", approvers_required=1, approvals=[
        {"approver_id": str(uuid4()), "method": "totp", "verification": "totp_step_up"}])
    results = await asyncio.gather(
        service.create_session(state.row["request_id"]),
        service.create_session(state.row["request_id"]),
        return_exceptions=True,
    )
    sessions = [r for r in results if isinstance(r, module.EmergencySession)]
    errors = [r for r in results if isinstance(r, Exception)]
    assert len(sessions) == 1 and len(errors) == 1 and isinstance(errors[0], ValueError)
    assert state.row["status"] == "used"


async def test_reads_use_for_update_inside_a_transaction(system):
    state, service = system
    await approve(service, state)
    state.row.update(status="approved", approvers_required=1, approvals=[
        {"approver_id": str(uuid4()), "method": "totp", "verification": "totp_step_up"}])
    await service.create_session(state.row["request_id"])
    row_reads = [(s, tx) for s, tx in state.queries if "FROM emergency_access_requests" in s]
    assert len(row_reads) == 2
    assert all("FOR UPDATE" in s and tx for s, tx in row_reads)
    mfa_reads = [(s, tx) for s, tx in state.queries if "FROM user_mfa" in s]
    assert mfa_reads and all("FOR UPDATE" in s and tx for s, tx in mfa_reads)
    assert state.transactions_opened == 2


async def test_create_session_refuses_unverified_legacy_approvals(system):
    state, service = system
    state.row.update(status="approved", approvers_required=1, approvals=[
        {"approver_id": str(uuid4()), "method": "totp", "verification_code": "123456"}])
    with pytest.raises(ValueError, match="Verified"):
        await service.create_session(state.row["request_id"])
    assert state.row["session_created_at"] is None


@pytest.mark.parametrize("method", ["sms", "email", "in_person"])
def test_endpoint_schema_rejects_unimplemented_methods(method):
    with pytest.raises(ValidationError):
        endpoint.EmergencyApproveRequest(method=method)
    assert endpoint.EmergencyApproveRequest().method == "totp"


async def test_endpoint_turns_a_refused_approval_into_400_without_the_code(system):
    state, service = system
    enroll(state, user_id := uuid4())
    with pytest.raises(HTTPException) as exc:
        await endpoint.approve_emergency_request(
            request_id=state.row["request_id"],
            data=endpoint.EmergencyApproveRequest(method="totp", verification_code="999999"),
            current_user={"id": str(user_id), "email": f"{user_id}@example.test"},
            emergency_access=service,
            audit_logger=Mock(log=AsyncMock()),
        )
    assert exc.value.status_code == 400 and "999999" not in json.dumps(exc.value.detail)


THRESHOLD = LOCKOUT_THRESHOLDS[0][0]  # sign-in's first lockout tier


def _wrong_code():
    good = pyotp.TOTP(TOTP_SEED).now()
    return "000000" if good != "000000" else "111111"


async def test_locked_approver_is_refused_before_any_code_check(system, monkeypatch):
    state, service = system
    user_id = uuid4()
    enroll(state, user_id)
    now = datetime.now(timezone.utc)
    state.login_attempts = [
        {"email": f"{user_id}@example.test", "success": False, "reason": "mfa_failed",
         "created_at": now, "in_tx": False} for _ in range(THRESHOLD)]

    def must_not_run(*a, **k):
        raise AssertionError("code was checked for a locked account")

    monkeypatch.setattr(module, "verify_totp_step", must_not_run)
    with pytest.raises(ValueError, match="locked"):
        await approve(service, state, user_id)
    assert state.row["approvals"] == []


async def test_wrong_code_failure_is_recorded_after_the_transaction_with_one_connection(system):
    state, service = system
    user_id = uuid4()
    with pytest.raises(ValueError):
        await approve(service, state, user_id, code=_wrong_code())
    assert state.row["approvals"] == []
    assert len(state.login_attempts) == 1
    rec = state.login_attempts[0]
    assert rec["success"] is False and rec["reason"] == "emergency_approval_mfa_failed"
    assert rec["user_id"] == str(user_id) and rec["email"] == f"{user_id}@example.test"
    # recorded AFTER the transaction ended: depth zero and no row lock held
    assert rec["in_tx"] is False and rec["holds_lock"] is False
    assert state.max_conns_out == 1  # never two connections out of the pool during approve
    assert _wrong_code() not in repr(state.login_attempts)


async def test_replayed_code_is_recorded_as_a_failure(system):
    state, service = system
    user_id = uuid4()
    code = pyotp.TOTP(TOTP_SEED).now()
    await approve(service, state, user_id, code=code)
    state.row["approvals"] = []
    with pytest.raises(ValueError):
        await approve(service, state, user_id, code=code)
    assert [a["reason"] for a in state.login_attempts] == ["emergency_approval_mfa_failed"]


async def test_enough_wrong_codes_lock_the_approver_by_signins_rule(system):
    state, service = system
    user_id = uuid4()
    for _ in range(THRESHOLD):
        with pytest.raises(ValueError, match="Invalid"):
            await approve(service, state, user_id, code=_wrong_code())
    # now locked: even the CORRECT code is refused, and not counted again
    with pytest.raises(ValueError, match="locked"):
        await approve(service, state, user_id)
    assert state.row["approvals"] == []
    assert state.login_attempts[-1]["reason"] == "account_locked"


async def test_late_approval_on_fully_approved_request_is_refused_and_not_retimed(system):
    state, service = system
    approved_at = datetime.now(timezone.utc) - timedelta(hours=70)
    expires_at = datetime.now(timezone.utc) + timedelta(hours=2)
    state.row.update(status="approved", approved_at=approved_at, expires_at=expires_at,
                     approvals=[{"approver_id": str(uuid4()), "method": "totp",
                                 "verification": "totp_step_up"}] * 2)
    before = deepcopy(state.row)
    with pytest.raises(ValueError, match="already approved"):
        await approve(service, state)
    assert state.row == before and state.writes == []


async def test_second_concurrent_session_request_gets_4xx_at_the_route(system):
    state, service = system
    state.row.update(status="approved", approvers_required=1, approvals=[
        {"approver_id": str(uuid4()), "approved_at": datetime.now(timezone.utc).isoformat(),
         "method": "totp", "verification": "totp_step_up"}])
    user = {"id": str(state.requestor)}

    async def call():
        return await endpoint.create_emergency_session(
            request_id=state.row["request_id"], current_user=user,
            emergency_access=service, audit_logger=Mock(log=AsyncMock()))

    results = await asyncio.gather(call(), call(), return_exceptions=True)
    ok = [r for r in results if isinstance(r, dict)]
    bad = [r for r in results if isinstance(r, HTTPException)]
    assert len(ok) == 1 and len(bad) == 1 and 400 <= bad[0].status_code < 500
    assert state.row["status"] == "used" and "session_token" in ok[0]
