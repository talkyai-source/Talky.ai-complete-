"""Second lock on the call-review service.

Every statement in the review service names the account in its SQL, not only
through row security. Each test runs the real method on a fake connection that
records ``(sql, args)`` and asserts the predicate text and the bound value.
"""
from __future__ import annotations

import re
import uuid
from contextlib import asynccontextmanager
from uuid import UUID

import pytest

from app.domain.services import conversation_review_service as svc_module
from app.domain.services.conversation_review_service import (
    ConversationReviewService,
    ReviewCallNotFoundError,
)

TENANT_A = UUID("a1111111-1111-4111-8111-111111111111")
TENANT_B = UUID("b2222222-2222-4222-8222-222222222222")
CALL = UUID("d4444444-4444-4444-8444-444444444444")
USER = UUID("c9999999-9999-4999-8999-999999999999")
REVIEW = UUID("11111111-1111-4111-8111-111111111111")
CALL_ROW = {
    "id": CALL, "campaign_id": None, "status": "completed",
    "prompt_template": None, "prompt_version": None, "prompt_hash": None,
}


def squash(sql: str) -> str:
    return " ".join(sql.split())


def bound_tenants(sql: str, args: tuple) -> list:
    return [args[int(n) - 1] for n in re.findall(r"\btenant_id\s*=\s*\$(\d+)", sql, re.I)]


class NoTransaction:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Conn:
    def __init__(self, answers=None):
        self.calls: list[tuple[str, tuple]] = []
        self.answers = dict(answers or {})

    def _answer(self, sql, default):
        for marker, value in self.answers.items():
            if marker in squash(sql):
                return value
        return default

    async def fetchrow(self, sql, *args):
        self.calls.append((sql, args))
        return self._answer(sql, None)

    async def fetch(self, sql, *args):
        self.calls.append((sql, args))
        return self._answer(sql, [])

    async def fetchval(self, sql, *args):
        self.calls.append((sql, args))
        return self._answer(sql, None)

    async def execute(self, sql, *args):
        self.calls.append((sql, args))
        return "INSERT 0 1"

    def transaction(self):
        return NoTransaction()


def patch_acquire(monkeypatch, conn):
    @asynccontextmanager
    async def fake(_pool, tenant_id=None, **_kwargs):
        yield conn

    monkeypatch.setattr(svc_module, "acquire_with_tenant", fake)


def svc() -> ConversationReviewService:
    return ConversationReviewService(object())


def statement(conn, marker):
    found = [(s, a) for s, a in conn.calls if marker in squash(s)]
    assert len(found) == 1, f"expected one statement with {marker!r}, got {len(found)}"
    return found[0]


# -- the six statements ------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_my_review_names_the_account(monkeypatch):
    conn = Conn({"FROM calls": CALL_ROW})
    patch_acquire(monkeypatch, conn)
    await svc().get_my_review(tenant_id=str(TENANT_A), call_id=str(CALL), user_id=str(USER))
    sql, args = statement(conn, "FROM conversation_reviews")
    assert "tenant_id = $3" in squash(sql)
    assert args == (CALL, USER, TENANT_A)


@pytest.mark.asyncio
async def test_list_for_call_names_the_account(monkeypatch):
    conn = Conn({"FROM calls": CALL_ROW})
    patch_acquire(monkeypatch, conn)
    await svc().list_for_call(tenant_id=str(TENANT_A), call_id=str(CALL))
    sql, args = statement(conn, "FROM conversation_reviews")
    text = squash(sql)
    assert "tenant_id = $2" in text
    assert text.index("tenant_id = $2") < text.index("ORDER BY")
    assert args == (CALL, TENANT_A)


@pytest.mark.asyncio
async def test_submit_upsert_only_touches_a_row_of_this_account(monkeypatch):
    row = {"id": REVIEW, "rating": 4, "review_tags": [], "comment": None}
    conn = Conn({"FROM calls": CALL_ROW, "INSERT INTO conversation_reviews": row})
    patch_acquire(monkeypatch, conn)
    monkeypatch.setattr(svc_module, "rewards_enabled", lambda: False)
    result = await svc().submit(
        tenant_id=str(TENANT_A), call_id=str(CALL), user_id=str(USER), rating=4,
    )
    assert result["awarded_points"] == 0
    sql, args = statement(conn, "INSERT INTO conversation_reviews")
    text = squash(sql)
    assert "WHERE conversation_reviews.tenant_id = $1" in text
    assert text.index("updated_at = NOW()") < text.index("WHERE conversation_reviews.tenant_id")
    assert text.index("WHERE conversation_reviews.tenant_id") < text.index("RETURNING")
    assert args[0] == TENANT_A


@pytest.mark.asyncio
async def test_submit_with_no_row_back_is_call_not_found_and_pays_nothing(monkeypatch, caplog):
    conn = Conn({"FROM calls": CALL_ROW})  # the upsert answers None
    patch_acquire(monkeypatch, conn)
    monkeypatch.setattr(svc_module, "rewards_enabled", lambda: True)
    with pytest.raises(ReviewCallNotFoundError, match="Call not found"):
        await svc().submit(
            tenant_id=str(TENANT_A), call_id=str(CALL), user_id=str(USER),
            rating=5, comment="useful",
        )
    assert not [c for c in conn.calls if "review_reward_ledger" in c[0]]
    assert "review_upsert_matched_another_account" in caplog.text


@pytest.mark.asyncio
async def test_award_ledger_reads_name_the_account(monkeypatch):
    conn = Conn({"SELECT 1 FROM review_reward_ledger": None, "SELECT count(*)": 0})
    patch_acquire(monkeypatch, conn)
    monkeypatch.setattr(svc_module, "rewards_enabled", lambda: True)
    points = await svc()._maybe_award(
        tenant_id=str(TENANT_A), user_id=str(USER), review_id=str(REVIEW),
        rating=5, tags=["good_conversation"], comment=None,
    )
    assert points > 0
    sql, args = statement(conn, "SELECT 1 FROM review_reward_ledger")
    assert "tenant_id = $2" in squash(sql)
    assert args == (REVIEW, TENANT_A)
    sql, args = statement(conn, "SELECT count(*) FROM review_reward_ledger")
    assert "tenant_id = $2" in squash(sql)
    assert args == (USER, TENANT_A)


@pytest.mark.asyncio
async def test_reward_balance_names_the_account(monkeypatch):
    conn = Conn({"FROM review_reward_ledger": {"total": 0, "entries": 0, "today": 0}})
    patch_acquire(monkeypatch, conn)
    await svc().reward_balance(tenant_id=str(TENANT_A), user_id=str(USER))
    sql, args = statement(conn, "FROM review_reward_ledger")
    assert "tenant_id = $2" in squash(sql)
    assert args == (USER, TENANT_A)


# -- behaviour: one user, two accounts -----------------------------------------------


class LedgerConn:
    """In-memory ledger that honours the tenant argument when a statement names one."""

    def __init__(self, entries):
        self.entries = list(entries)  # (tenant, user, points[, review])

    @staticmethod
    def _tenant(sql, args):
        return args[1] if "tenant_id = $2" in squash(sql) else None

    def _mine(self, sql, args):
        user, tenant = args[0], self._tenant(sql, args)
        return [e for e in self.entries
                if e[1] == user and (tenant is None or e[0] == tenant)]

    async def fetchval(self, sql, *args):
        if "WHERE review_id = $1" in squash(sql):
            tenant = self._tenant(sql, args)
            paid = [e for e in self.entries
                    if len(e) > 3 and e[3] == args[0] and (tenant is None or e[0] == tenant)]
            return 1 if paid else None
        return len(self._mine(sql, args))

    async def execute(self, sql, *args):
        assert "INSERT INTO review_reward_ledger" in squash(sql)
        tenant, user, review, points = args
        self.entries.append((tenant, user, points, review))
        return "INSERT 0 1"

    async def fetchrow(self, sql, *args):
        mine = self._mine(sql, args)
        return {"total": sum(e[2] for e in mine), "entries": len(mine), "today": len(mine)}


@pytest.mark.asyncio
async def test_balance_counts_only_the_current_account(monkeypatch):
    conn = LedgerConn([(TENANT_A, USER, 10), (TENANT_A, USER, 10), (TENANT_B, USER, 50)])
    patch_acquire(monkeypatch, conn)
    out = await svc().reward_balance(tenant_id=str(TENANT_A), user_id=str(USER))
    assert (out["total_points"], out["entries"]) == (20, 2)
    out = await svc().reward_balance(tenant_id=str(TENANT_B), user_id=str(USER))
    assert (out["total_points"], out["entries"]) == (50, 1)


@pytest.mark.asyncio
async def test_daily_cap_counts_only_the_current_account(monkeypatch):
    """At the cap in one account, a user is still paid in another and not in the first."""
    monkeypatch.setattr(svc_module, "rewards_enabled", lambda: True)
    monkeypatch.setattr(svc_module, "reward_daily_cap", lambda: 5)
    conn = LedgerConn([(TENANT_B, USER, 10, uuid.uuid4()) for _ in range(5)])
    patch_acquire(monkeypatch, conn)
    award = dict(user_id=str(USER), rating=5, tags=["good_conversation"], comment=None)
    paid_here = await svc()._maybe_award(
        tenant_id=str(TENANT_A), review_id=str(uuid.uuid4()), **award)
    paid_at_cap = await svc()._maybe_award(
        tenant_id=str(TENANT_B), review_id=str(uuid.uuid4()), **award)
    assert paid_here > 0 and paid_at_cap == 0
    assert [e[0] for e in conn.entries].count(TENANT_A) == 1
    assert [e[0] for e in conn.entries].count(TENANT_B) == 5
