"""Check operator reads and delivery-ledger serialization on disposable PostgreSQL."""
import asyncio
import importlib.util
import re
import sys
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from tests.helpers.support_db import support_db  # noqa: F401 - restricted role, loopback DB only

pytestmark = pytest.mark.integration
VERSION = "2026-12-23"
SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "send_privacy_notice_email.py"


@pytest.fixture
def job():
    spec = importlib.util.spec_from_file_location("privacy_email_pg", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def message_files(tmp_path):
    subject, body = tmp_path / "subject.txt", tmp_path / "body.txt"
    subject.write_text("Synthetic notice", encoding="utf-8")
    body.write_text("Synthetic test copy.", encoding="utf-8")
    return ["--subject-file", str(subject), "--body-file", str(body)]


async def add_membership(db, person, role, tenant="a"):
    assert await db.owner.fetchval(
        """INSERT INTO tenant_users (user_id, tenant_id, role_id, status)
           SELECT $1, $2, id, 'active' FROM roles WHERE name = $3
           ON CONFLICT (user_id, tenant_id) DO UPDATE SET role_id = EXCLUDED.role_id, status = 'active'
           RETURNING user_id""",
        db.users[person], db.tenants[tenant], role,
    ) == db.users[person]


async def ledger_row(db, user):
    return await db.owner.fetchrow(
        "SELECT outcome, sent_at FROM privacy_notice_emails WHERE user_id=$1 AND policy_version=$2",
        user, VERSION,
    )


async def test_membership_role_and_read_only_preview(job, support_db, message_files):  # noqa: F811
    db = support_db
    # Each profile's legacy role disagrees with its active membership.
    await add_membership(db, "a_user", "tenant_admin")
    await add_membership(db, "a_admin", "readonly")
    transport = AsyncMock(return_value=True)
    async with db.pool.acquire() as conn:
        for person, expected_calls in (("a_admin", 0), ("a_user", 1)):
            user = db.users[person]
            args = ["--policy-version", VERSION, "--only-user", str(user), "--recipients", "account-admins"]
            # A selected person who is not eligible is refused (exit 2) in both modes.
            expected_exit = 0 if expected_calls else 2
            assert await job.run(job.parse_args(args), conn, transport) == expected_exit
            transport.assert_not_awaited()
            assert await ledger_row(db, user) is None
            assert await job.run(job.parse_args([*args, "--send", *message_files]), conn, transport) == expected_exit
            assert transport.await_count == expected_calls
            row = await ledger_row(db, user)
            if expected_calls:
                assert row["outcome"] == "sent" and row["sent_at"] is not None
            else:
                assert row is None


async def test_two_connections_see_committed_claim_and_cannot_both_deliver(job, support_db, message_files, capfd):  # noqa: F811
    db = support_db
    user = db.users["a_user"]
    await add_membership(db, "a_user", "tenant_admin")
    args = job.parse_args(["--only-user", str(user), "--send", "--policy-version", VERSION, *message_files])
    entered, release = asyncio.Event(), asyncio.Event()

    async def wait_for_competitor(**message):
        entered.set()
        await release.wait()
        return True

    sender = AsyncMock(side_effect=wait_for_competitor)
    competitor = AsyncMock(return_value=True)
    async with db.pool.acquire() as first, db.pool.acquire() as second:
        attempt = asyncio.create_task(job.run(args, first, sender))
        try:
            await asyncio.wait_for(entered.wait(), timeout=10)
            row = await ledger_row(db, user)
            assert row["outcome"] == "failed" and row["sent_at"] is None
            capfd.readouterr()
            assert await asyncio.wait_for(job.run(args, second, competitor), timeout=5) == 2
            competitor.assert_not_awaited()
            # The lock refused it, not the ledger: without the lock the reason would be "previously failed".
            assert "Another send is running for this policy version." in capfd.readouterr().err
        finally:
            release.set()
            result = await asyncio.wait_for(attempt, timeout=10)
        assert result == 0
        sender.assert_awaited_once()
        row = await ledger_row(db, user)
        assert row["outcome"] == "sent" and row["sent_at"] is not None
        assert await job.run(args, second, competitor) == 2  # selected and already sent
        competitor.assert_not_awaited()
        assert await ledger_row(db, user) == row


async def test_changed_verified_address_between_preview_and_claim_is_left_for_next_run(job, support_db, message_files):  # noqa: F811
    db = support_db
    user = db.users["a_user"]
    await add_membership(db, "a_user", "tenant_admin")
    args = job.parse_args(["--only-user", str(user), "--send", "--policy-version", VERSION, *message_files])
    replacement = f"updated-{user}@example.invalid"
    sender = AsyncMock(return_value=True)

    async with db.pool.acquire() as conn:
        class ChangeAddressAfterRead:
            def __getattr__(self, name):
                return getattr(conn, name)

            async def fetch(self, *query_args):
                rows = await conn.fetch(*query_args)
                await db.owner.execute("UPDATE user_profiles SET email=$1 WHERE id=$2", replacement, user)
                return rows

        assert await job.run(args, ChangeAddressAfterRead(), sender) == 0
        sender.assert_not_awaited()
        assert await ledger_row(db, user) is None
        assert await job.run(args, conn, sender) == 0
        sender.assert_awaited_once()
        assert sender.await_args.kwargs["recipient_email"] == replacement


# --- the SQL's own rules, on real rows ---

def sent_to(transport):
    return {call.kwargs["recipient_email"] for call in transport.await_args_list}


def address(db, person):
    return f"{db.users[person]}@example.invalid"


async def run_send(job, db, message_files, transport, *flags):
    async with db.pool.acquire() as conn:
        options = job.parse_args(["--policy-version", VERSION, "--send", *message_files, *map(str, flags)])
        return await job.run(options, conn, transport)


@pytest.mark.parametrize("case", ["inactive membership", "unverified address", "deactivated person", "platform staff"])
async def test_sql_rules_exclude_each_kind_of_person_and_count_the_reason(job, support_db, message_files, capfd, case):  # noqa: F811
    db = support_db
    person, reason = {
        "inactive membership": ("a_user", "no active membership"),
        "unverified address": ("a_user", "unverified"),
        "deactivated person": ("a_user", "inactive"),
        "platform staff": ("staff", "platform staff"),
    }[case]
    if person != "staff":
        await add_membership(db, person, "user")
    user = db.users[person]
    if case == "inactive membership":
        await db.owner.execute("UPDATE tenant_users SET status='suspended' WHERE user_id=$1", user)
    elif case == "unverified address":
        await db.owner.execute("UPDATE user_profiles SET is_verified=FALSE WHERE id=$1", user)
    elif case == "deactivated person":
        await db.owner.execute("UPDATE user_profiles SET is_active=FALSE WHERE id=$1", user)
    transport = AsyncMock(return_value=True)
    assert await run_send(job, db, message_files, transport, "--only-user", user) == 2
    transport.assert_not_awaited()
    assert await ledger_row(db, user) is None
    output = capfd.readouterr()
    text = output.out + output.err
    assert f"selected user is not eligible: {reason}" in text
    assert re.search(rf"(?m)^{re.escape(reason)}: 1$", text), text


async def test_account_admins_option_sends_only_to_account_admins(job, support_db, message_files):  # noqa: F811
    db = support_db
    await add_membership(db, "a_user", "user")
    await add_membership(db, "a_colleague", "readonly")
    await add_membership(db, "a_admin", "tenant_admin")
    transport = AsyncMock(return_value=True)
    # No pause: the shared test database may hold other eligible admins, and the default pause is 60 seconds a batch.
    assert await run_send(job, db, message_files, transport, "--recipients", "account-admins",
                          "--max-per-run", 1000, "--pause-seconds", 0) == 0
    mine = {address(db, name) for name in ("a_user", "a_colleague", "a_admin")}
    assert sent_to(transport) & mine == {address(db, "a_admin")}
    assert await ledger_row(db, db.users["a_user"]) is None
    assert (await ledger_row(db, db.users["a_admin"]))["outcome"] == "sent"


async def test_failed_person_is_sent_to_again_only_with_retry_failed(job, support_db, message_files):  # noqa: F811
    db = support_db
    user = db.users["a_user"]
    await add_membership(db, "a_user", "user")
    await db.owner.execute(
        "INSERT INTO privacy_notice_emails (user_id, policy_version, outcome) VALUES ($1, $2, 'failed')", user, VERSION)
    transport = AsyncMock(return_value=True)
    assert await run_send(job, db, message_files, transport, "--only-user", user) == 2
    transport.assert_not_awaited()
    assert (await ledger_row(db, user))["outcome"] == "failed"
    # The SQL guard itself: with no retry flag the claim returns no row, whatever the planner did.
    counts = job.Counter()
    options = job.parse_args(["--policy-version", VERSION, "--only-user", str(user)])
    row = {"user_id": user, "address_key": address(db, "a_user").lower()}
    async with db.pool.acquire() as conn:
        assert await job.claim_recipient(options, conn, row, counts) is None
    assert counts["claim unavailable"] == 1 and transport.await_count == 0
    assert await run_send(job, db, message_files, transport, "--only-user", user, "--retry-failed") == 0
    transport.assert_awaited_once()
    assert (await ledger_row(db, user))["outcome"] == "sent"


async def test_exclude_partner_users_uses_both_partner_links(job, support_db, message_files):  # noqa: F811
    db = support_db
    partner_id, linked_by_white_label, linked_by_partner_id = uuid4(), uuid4(), uuid4()
    people = {"wl": uuid4(), "old": uuid4()}
    try:
        await db.owner.execute(
            "INSERT INTO white_label_partners (id, tenant_id, company_name) VALUES ($1, $2, 'Synthetic partner')",
            partner_id, db.tenants["b"])
        for tenant, column, target in ((linked_by_white_label, "white_label_partner_id", partner_id),
                                       (linked_by_partner_id, "partner_id", db.tenants["b"])):
            await db.owner.execute(
                f"INSERT INTO tenants (id, business_name, subscription_status, status, {column}) "
                "VALUES ($1, 'Synthetic customer', 'active', 'active', $2)", tenant, target)
        for key, tenant in (("wl", linked_by_white_label), ("old", linked_by_partner_id)):
            await db.owner.execute(
                """INSERT INTO user_profiles (id, email, name, tenant_id, role, is_active, is_verified, email_verified_at)
                   VALUES ($1, $2, 'Synthetic', $3, 'user', TRUE, TRUE, now())""",
                people[key], f"{people[key]}@example.invalid", tenant)
            await db.owner.execute(
                "INSERT INTO tenant_users (user_id, tenant_id, role_id, status) "
                "SELECT $1, $2, id, 'active' FROM roles WHERE name = 'user'", people[key], tenant)
        await add_membership(db, "a_user", "user")
        for key in people:
            transport = AsyncMock(return_value=True)
            assert await run_send(job, db, message_files, transport, "--only-user", people[key],
                                  "--exclude-partner-users") == 2
            transport.assert_not_awaited()
        transport = AsyncMock(return_value=True)
        assert await run_send(job, db, message_files, transport, "--only-user", db.users["a_user"],
                              "--exclude-partner-users") == 0
        for key in people:
            transport = AsyncMock(return_value=True)
            assert await run_send(job, db, message_files, transport, "--only-user", people[key]) == 0
            transport.assert_awaited_once()
    finally:
        await db.owner.execute("DELETE FROM privacy_notice_emails WHERE user_id = ANY($1::uuid[])", list(people.values()))
        await db.owner.execute("DELETE FROM tenant_users WHERE user_id = ANY($1::uuid[])", list(people.values()))
        await db.owner.execute("DELETE FROM user_profiles WHERE id = ANY($1::uuid[])", list(people.values()))
        await db.owner.execute("DELETE FROM tenants WHERE id = ANY($1::uuid[])", [linked_by_white_label, linked_by_partner_id])
        await db.owner.execute("DELETE FROM white_label_partners WHERE id = $1", partner_id)


@pytest.mark.parametrize("account_status", ["active", "suspended", "pending_deletion"])
async def test_accounts_that_are_not_active_are_counted_in_both_modes_and_still_receive(
        job, support_db, message_files, capfd, account_status):  # noqa: F811
    db = support_db
    user = db.users["a_user"]
    await add_membership(db, "a_user", "user")
    await db.owner.execute("UPDATE tenants SET status=$1 WHERE id=$2", account_status, db.tenants["a"])
    expected = 0 if account_status == "active" else 1
    label = "of these, in an account that is not active"
    transport = AsyncMock(return_value=True)
    async with db.pool.acquire() as conn:
        dry = job.parse_args(["--policy-version", VERSION, "--only-user", str(user)])
        assert await job.run(dry, conn, transport) == 0
    assert re.search(rf"(?m)^{label}: {expected}$", capfd.readouterr().out)
    assert await run_send(job, db, message_files, transport, "--only-user", user) == 0
    assert re.search(rf"(?m)^{label}: {expected}$", capfd.readouterr().out)
    transport.assert_awaited_once()
