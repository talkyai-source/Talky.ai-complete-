"""Check operator reads and delivery-ledger serialization on disposable PostgreSQL."""
import asyncio
import importlib.util
import sys
from pathlib import Path
from unittest.mock import AsyncMock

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


async def add_membership(db, person, role):
    assert await db.owner.fetchval(
        """INSERT INTO tenant_users (user_id, tenant_id, role_id, status)
           SELECT $1, $2, id, 'active' FROM roles WHERE name = $3
           ON CONFLICT (user_id, tenant_id) DO UPDATE SET role_id = EXCLUDED.role_id, status = 'active'
           RETURNING user_id""",
        db.users[person], db.tenants["a"], role,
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
            assert await job.run(job.parse_args(args), conn, transport) == 0
            transport.assert_not_awaited()
            assert await ledger_row(db, user) is None
            assert await job.run(job.parse_args([*args, "--send", *message_files]), conn, transport) == 0
            assert transport.await_count == expected_calls
            row = await ledger_row(db, user)
            if expected_calls:
                assert row["outcome"] == "sent" and row["sent_at"] is not None
            else:
                assert row is None


async def test_two_connections_see_committed_claim_and_cannot_both_deliver(job, support_db, message_files):  # noqa: F811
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
            assert await asyncio.wait_for(job.run(args, second, competitor), timeout=5) == 2
            competitor.assert_not_awaited()
        finally:
            release.set()
            result = await asyncio.wait_for(attempt, timeout=10)
        assert result == 0
        sender.assert_awaited_once()
        row = await ledger_row(db, user)
        assert row["outcome"] == "sent" and row["sent_at"] is not None
        assert await job.run(args, second, competitor) == 0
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
