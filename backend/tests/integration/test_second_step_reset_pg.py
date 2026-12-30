"""A staff member who lost their second sign-in step is let in again by two colleagues (PostgreSQL).

Three staff with real rows, over the HTTP routes, as a restricted database role.
"""
from uuid import UUID, uuid4

import pyotp
import pytest
import pytest_asyncio
from cryptography.fernet import Fernet

from app.api.v1 import dependencies
from app.api.v1.dependencies import get_emergency_access
from app.api.v1.endpoints import emergency_access
from app.core import postgres_adapter
from app.core.security import second_step_reset
from app.core.security.emergency_access import EmergencyAccess
from app.core.security.recovery import store_recovery_codes
from app.core.security.totp import encrypt_totp_secret
from tests.helpers.support_db import PEOPLE, require_test_dsn, support_db  # noqa: F401 - restricted database role

pytestmark = pytest.mark.integration
REASON = "A colleague lost their phone and their recovery codes"


class Team:
    def __init__(self, db):
        self.db = db
        self.seeds, self.requests = {}, []

    async def add_staff(self, name):
        user_id = uuid4()
        await self.db.owner.execute(
            "INSERT INTO user_profiles (id, email, name, role, is_active, is_verified, email_verified_at, "
            "password_hash, mfa_enabled) VALUES ($1, $2, $3, 'platform_admin', TRUE, TRUE, now(), 'kept', TRUE)",
            user_id, f"{user_id}@example.invalid", f"Test {name}")
        self.db.users[name] = user_id
        self.seeds[name] = pyotp.random_base32()
        await self.db.owner.execute(
            "INSERT INTO user_mfa (user_id, totp_secret_enc, enabled, verified_at) VALUES ($1, $2, TRUE, now())",
            user_id, encrypt_totp_secret(self.seeds[name]))
        await store_recovery_codes(self.db.owner, str(user_id), ["AAAA-" + str(user_id)[:4]])
        await self.db.owner.execute(
            "INSERT INTO security_sessions (user_id, session_token_hash, expires_at) "
            "VALUES ($1, $2, now() + interval '1 day')", user_id, uuid4().hex)
        await self.db.owner.execute(
            "INSERT INTO refresh_tokens (user_id, token_hash, family_id, expires_at) "
            "VALUES ($1, $2, $3, now() + interval '1 day')", user_id, uuid4().hex, uuid4())
        await self.db.owner.execute(
            "INSERT INTO mfa_challenges (user_id, challenge_hash, expires_at) "
            "VALUES ($1, $2, now() + interval '5 minutes')", user_id, uuid4().hex)

    async def state(self, name):
        """(second step on, on profile, recovery codes, live sessions, live refresh tokens, open challenges, password)"""
        return tuple((await self.db.owner.fetchrow(
            "SELECT m.enabled, p.mfa_enabled, "
            "(SELECT count(*) FROM recovery_codes WHERE user_id = p.id), "
            "(SELECT count(*) FROM security_sessions WHERE user_id = p.id AND NOT revoked), "
            "(SELECT count(*) FROM refresh_tokens WHERE user_id = p.id AND revoked_at IS NULL), "
            "(SELECT count(*) FROM mfa_challenges WHERE user_id = p.id AND NOT used), p.password_hash "
            "FROM user_profiles p JOIN user_mfa m ON m.user_id = p.id WHERE p.id = $1", self.db.users[name])).values())

    async def ask(self, person="staff", subject="lost", **extra):
        body = {"scenario": "platform_admin_lockout", "justification": REASON,
                "requested_access": ["second_step_reset"], "subject_user_id": str(self.db.users[subject]), **extra}
        answer = await self.db.http(person, "POST", "/admin/emergency/request", json=body)
        if answer.status_code == 200:
            self.requests.append(answer.json()["request_id"])
        return answer

    async def approve(self, request_id, person):
        # A code cannot be used twice; tests approve faster than it changes.
        await self.db.owner.execute("UPDATE user_mfa SET last_used_at = NULL WHERE user_id = $1", self.db.users[person])
        return await self.db.http(person, "POST", f"/admin/emergency/{request_id}/approve",
                                  json={"verification_code": pyotp.TOTP(self.seeds[person]).now()})

    async def started(self, approver="second"):
        asked = await self.ask()
        assert asked.status_code == 200, asked.text
        request_id = asked.json()["request_id"]
        assert (await self.approve(request_id, approver)).json()["fully_approved"] is True
        session = await self.db.http("staff", "POST", f"/admin/emergency/{request_id}/session")
        assert session.status_code == 200 and session.json()["permissions"] == ["second_step_reset"]
        return request_id, session.json()["session_token"]

    async def reset(self, request_id, token, person="staff"):
        return await self.db.http(person, "POST", f"/admin/emergency/{request_id}/reset-second-step",
                                  json={"session_token": token})


@pytest_asyncio.fixture
async def team(support_db, monkeypatch):  # noqa: F811
    db = support_db
    monkeypatch.setattr(postgres_adapter, "_DATABASE_URL", require_test_dsn())
    monkeypatch.setattr(dependencies, "get_db_client", lambda: postgres_adapter.Client(db.pool))
    monkeypatch.setenv("TOTP_ENCRYPTION_KEY", Fernet.generate_key().decode())
    db.app.include_router(emergency_access.router, prefix="/api/v1")
    db.app.dependency_overrides[get_emergency_access] = lambda: EmergencyAccess(db.pool)
    # The only staff in the database must be the three made here.
    others = [row["id"] for row in await db.owner.fetch(
        "UPDATE user_profiles SET is_active = FALSE WHERE role = 'platform_admin' AND is_active AND id <> $1 "
        "RETURNING id", db.users["staff"])]
    staff = db.users.pop("staff")
    await db.owner.execute("DELETE FROM user_profiles WHERE id = $1", staff)
    for name in ("second", "lost", "fourth"):
        monkeypatch.setitem(PEOPLE, name, ("platform_admin", None))
    built = Team(db)
    for name in ("staff", "second", "lost"):
        await built.add_staff(name)
    try:
        yield built
    finally:
        ids = [db.users[name] for name in built.seeds]
        await db.owner.execute("SET app.bypass_rls = 'on'")
        await db.owner.execute("DELETE FROM emergency_access_requests WHERE requestor_id = ANY($1::uuid[])", ids)
        await db.owner.execute("DELETE FROM audit_logs WHERE actor_id = ANY($1::uuid[])", ids)
        for table in ("login_attempts", "mfa_challenges", "refresh_tokens", "security_sessions",
                      "recovery_codes", "user_mfa"):
            await db.owner.execute(f"DELETE FROM {table} WHERE user_id = ANY($1::uuid[])", ids)
        await db.owner.execute("UPDATE user_profiles SET is_active = TRUE WHERE id = ANY($1::uuid[])", others)


BEFORE = (True, True, 1, 1, 1, 1, "kept")


async def test_two_colleagues_let_a_locked_out_one_in_again(team):
    db = team.db
    others = [await team.state("staff"), await team.state("second")]
    asked = await team.ask()
    assert asked.status_code == 200, asked.text
    assert asked.json()["approvals_required"] == 1  # only one other person can approve
    request_id = asked.json()["request_id"]

    detail = (await db.http("second", "GET", f"/admin/emergency/{request_id}")).json()
    assert detail["opens"] == "Reset a colleague's second sign-in step"
    assert detail["subject_name"] == "Test lost" and detail["subject_email"].startswith(str(db.users["lost"]))
    assert detail["requested_access"] == ["second_step_reset"]
    row, = [r for r in (await db.http("second", "GET", "/admin/emergency/requests")).json()["requests"]
            if r["request_id"] == request_id]
    assert (row["subject_name"], row["requested_access"]) == ("Test lost", ["second_step_reset"])

    # The person it is about cannot approve it.
    assert (await team.approve(request_id, "lost")).status_code == 400
    assert (await team.approve(request_id, "second")).json()["fully_approved"] is True
    token = (await db.http("staff", "POST", f"/admin/emergency/{request_id}/session")).json()["session_token"]
    assert await team.state("lost") == BEFORE

    lost = db.users["lost"]
    assert not await second_step_reset.setup_is_open(db.owner, lost), "an approval alone opens nothing"
    done = await team.reset(request_id, token)
    assert done.status_code == 200, done.text
    assert await second_step_reset.setup_is_open(db.owner, str(lost)) and not await second_step_reset.setup_is_open(db.owner, db.users["second"])
    await db.owner.execute(
        "UPDATE emergency_access_requests SET session_terminated_at = now() - interval '25 hours' WHERE request_id = $1",
        UUID(request_id))
    assert not await second_step_reset.setup_is_open(db.owner, lost), "open for one day only"
    assert done.json()["sessions_signed_out"] == 1 and done.json()["next_step"].startswith("They set up")
    assert await team.state("lost") == (False, False, 0, 0, 0, 0, "kept")
    assert [await team.state("staff"), await team.state("second")] == others == [BEFORE, BEFORE]

    detail = (await db.http("second", "GET", f"/admin/emergency/{request_id}")).json()
    assert detail["session_terminated_at"] and detail["actions_taken"][0]["action"] == "second_step_reset"
    audit = await db.owner.fetchrow(
        "SELECT actor_id, resource_id, metadata FROM audit_logs WHERE action = 'second_step_reset' AND actor_id = $1",
        db.users["staff"])
    assert audit["resource_id"] == db.users["lost"] and request_id in str(audit["metadata"])

    # One reset per session.
    await db.owner.execute("UPDATE user_mfa SET enabled = TRUE, verified_at = now() WHERE user_id = $1", db.users["lost"])
    assert (await team.reset(request_id, token)).status_code == 409
    assert (await team.state("lost"))[0] is True


async def test_nothing_changes_without_the_right_live_session(team):
    db = team.db
    request_id, token = await team.started()
    other_id, other_token = await team.started()

    assert (await team.reset(request_id, "wrong" * 10)).status_code == 403
    assert (await team.reset(request_id, other_token)).status_code == 403
    assert (await team.reset(request_id, token, person="second")).status_code == 403
    assert (await team.reset(request_id, token, person="lost")).status_code == 403
    assert (await team.reset(str(uuid4()), token)).status_code == 404

    ended = await db.http("staff", "DELETE", f"/admin/emergency/{request_id}/session")
    assert ended.status_code == 200
    assert (await team.reset(request_id, token)).status_code == 409
    assert (await db.http("staff", "DELETE", f"/admin/emergency/{request_id}/session")).status_code == 409

    await db.owner.execute(
        "UPDATE emergency_access_requests SET expires_at = now() - interval '1 second' WHERE request_id = $1::uuid",
        other_id)
    assert (await team.reset(other_id, other_token)).status_code == 409
    assert await team.state("lost") == BEFORE


async def test_the_colleague_must_still_be_active_staff(team):
    request_id, token = await team.started()
    await team.db.owner.execute("UPDATE user_profiles SET is_active = FALSE WHERE id = $1", team.db.users["lost"])
    assert (await team.reset(request_id, token)).status_code == 409
    assert await team.state("lost") == BEFORE


@pytest.mark.parametrize("step", ["revoke_all_user_refresh_tokens", "audit"])
async def test_a_failure_in_the_middle_changes_nothing(team, monkeypatch, step):
    request_id, token = await team.started()

    async def fail(*args, **kwargs):
        raise RuntimeError("synthetic failure")

    with monkeypatch.context() as fault:
        if step == "audit":
            fault.setattr(team.db.audit, "log_in_transaction", fail)
        else:
            fault.setattr(second_step_reset, step, fail)
        with pytest.raises(RuntimeError):
            await team.reset(request_id, token)
    assert await team.state("lost") == BEFORE
    row = await team.db.owner.fetchrow(
        "SELECT session_terminated_at, actions_taken::text AS actions FROM emergency_access_requests "
        "WHERE request_id = $1::uuid", request_id)
    assert row["session_terminated_at"] is None and row["actions"] == "[]"

    # The same session still works once the fault is gone.
    assert (await team.reset(request_id, token)).status_code == 200


async def test_who_may_ask_and_what_needs_two_approvals(team):
    db = team.db
    assert (await team.ask(subject="staff")).status_code == 400
    assert (await team.ask(requested_access=["users:read"])).status_code == 400
    assert (await team.ask(subject="a_admin")).status_code == 400
    assert (await team.ask(person="a_admin")).status_code == 403
    assert (await team.ask(scenario="security_incident")).status_code == 400

    await team.add_staff("fourth")
    asked = await team.ask()
    assert asked.json()["approvals_required"] == 2
    request_id = asked.json()["request_id"]
    assert (await team.approve(request_id, "second")).json()["fully_approved"] is False
    assert (await team.approve(request_id, "lost")).status_code == 400
    assert (await team.approve(request_id, "fourth")).json()["fully_approved"] is True

    await db.owner.execute("UPDATE user_mfa SET enabled = FALSE WHERE user_id = ANY($1::uuid[])",
                           [db.users["second"], db.users["fourth"]])
    refused = await team.ask()
    assert refused.status_code == 409 and "No other platform admin" in refused.text


async def test_a_waiting_request_has_nothing_to_end_or_review(team):
    db = team.db
    request_id = (await team.ask()).json()["request_id"]
    assert (await db.http("staff", "DELETE", f"/admin/emergency/{request_id}/session")).status_code == 409
    review = await db.http("staff", "POST", f"/admin/emergency/{request_id}/review", json={"notes": "Too early"})
    assert review.status_code == 409
    assert await db.owner.fetchval(
        "SELECT review_notes FROM emergency_access_requests WHERE request_id = $1::uuid", request_id) is None
