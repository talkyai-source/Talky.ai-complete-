"""HTTP behaviour: help search, signed attachment content and the staff support console."""
from __future__ import annotations

import time
from datetime import datetime, timezone
from uuid import uuid4

import asyncpg
import pytest

from app.api.v1.dependencies import get_db_pool
from app.api.v1.endpoints.support import admin, attachments, conversations
from app.domain.services.support import attachment_files
from app.domain.services.support.attachment_files import sign_download
from tests.unit.test_route_behaviour_b_fakes import (
    OTHER_WORKSPACE, WORKSPACE, FakePool, account, admin_rules, build_app, call,
)

SEARCH = "/api/v1/support/articles/search"
ARTICLES = "/api/v1/admin/support/articles"
METRICS = "/api/v1/admin/support/metrics"


@pytest.fixture(autouse=True)
def _support_switched_on(monkeypatch):
    def unavailable():
        raise RuntimeError("Container not initialized")

    monkeypatch.setattr("app.core.container.get_db_pool_from_container", unavailable)
    monkeypatch.setenv("SUPPORT_ENABLED", "true")
    monkeypatch.delenv("SUPPORT_TENANT_ALLOWLIST", raising=False)


def _app(router, user, pool):
    return build_app(router, user=user, overrides={get_db_pool: lambda: pool})


# ---- 23. GET /support/articles/search --------------------------------------

_HIT = {"slug": "billing", "title": "Billing", "section": "Invoices", "headline": "Where <b>invoices</b> are",
        "body_md": "Body", "url": "https://example.com/help/billing"}


async def test_search_returns_snippets_scoped_to_the_callers_workspace():
    pool = FakePool(("support_kb_articles", [_HIT]))
    response = await call(_app(conversations.router, account(role="user"), pool), "GET", SEARCH,
                          params={"q": "invoices"})
    assert response.status_code == 200, response.text
    [item] = response.json()["items"]
    assert (item["slug"], item["title"], item["section"], item["url"]) == (
        "billing", "Billing", "Invoices", _HIT["url"])
    assert "invoices" in item["snippet"] and "<b>" not in item["snippet"]
    assert pool.conn.statements(f"app.current_tenant_id = '{WORKSPACE}'")
    [(_sql, args)] = pool.conn.statements("support_kb_articles")
    assert args[0] == "invoices" and args[1] == 8


async def test_search_with_too_short_a_query_does_not_touch_the_database():
    pool = FakePool()
    response = await call(_app(conversations.router, account(), pool), "GET", SEARCH, params={"q": "a"})
    assert response.status_code == 200 and response.json() == {"items": []}
    assert pool.conn.log == []


@pytest.mark.parametrize("user,expected", [(None, 401), (account(role="readonly"), 403)])
async def test_search_refuses_callers_without_the_right(user, expected):
    pool = FakePool()
    response = await call(_app(conversations.router, user, pool), "GET", SEARCH, params={"q": "invoices"})
    assert response.status_code == expected, response.text
    assert pool.conn.log == []


async def test_search_is_hidden_from_a_workspace_outside_the_allowlist(monkeypatch):
    monkeypatch.setenv("SUPPORT_TENANT_ALLOWLIST", OTHER_WORKSPACE)
    pool = FakePool()
    response = await call(_app(conversations.router, account(), pool), "GET", SEARCH, params={"q": "invoices"})
    assert response.status_code == 404
    assert pool.conn.log == []


async def test_search_database_failure_is_a_retryable_503():
    pool = FakePool(("support_kb_articles", asyncpg.PostgresError("synthetic")))
    response = await call(_app(conversations.router, account(), pool), "GET", SEARCH, params={"q": "invoices"})
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "support_unavailable"


# ---- 24. GET /support/attachments/{id}/content (signed link) ---------------

ATTACHMENT = uuid4()


@pytest.fixture
def stored_file(tmp_path, monkeypatch):
    # The environment may hold no key; the settings are read once per process.
    monkeypatch.setattr(attachment_files, "_signing_key", lambda: b"synthetic-link-key")
    monkeypatch.setenv("SUPPORT_ATTACHMENT_LOCAL_DIR", str(tmp_path))
    (tmp_path / "synthetic.txt").write_bytes(b"synthetic attachment")
    return {"id": ATTACHMENT, "storage_backend": "local", "storage_key": "synthetic.txt",
            "filename": 'no"te.txt', "content_type": "text/plain"}


async def _content(row, expires, signature, attachment_id=ATTACHMENT):
    pool = FakePool(("FROM support_ticket_attachments", row))
    response = await call(
        _app(attachments.router, None, pool), "GET",
        f"/api/v1/support/attachments/{attachment_id}/content",
        params={"expires": expires, "signature": signature},
    )
    return response, pool


async def test_a_valid_link_serves_the_stored_bytes_as_a_private_download(stored_file):
    response, pool = await _content(stored_file, *sign_download(str(ATTACHMENT)))
    assert response.status_code == 200, response.text
    assert response.content == b"synthetic attachment"
    assert response.headers["content-disposition"] == 'attachment; filename="note.txt"'
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["cache-control"] == "private, no-store"
    [(_sql, args)] = pool.conn.statements("FROM support_ticket_attachments")
    assert args == (ATTACHMENT,)


@pytest.mark.parametrize("case", ["expired", "forged", "other_attachment", "lifetime_extended"])
async def test_a_bad_link_is_refused_before_the_file_is_looked_up(stored_file, case):
    if case == "expired":
        expires, signature = sign_download(str(ATTACHMENT), now=time.time() - 3600)
    elif case == "forged":
        expires, signature = sign_download(str(ATTACHMENT))
        signature = uuid4().hex + uuid4().hex
    elif case == "other_attachment":
        # A link issued for someone else's file does not open this one.
        expires, signature = sign_download(str(uuid4()))
    else:
        expires, signature = sign_download(str(ATTACHMENT))
        expires += 1
    response, pool = await _content(stored_file, expires, signature)
    assert response.status_code == 403, response.text
    assert response.json()["detail"]["code"] == "link_expired"
    assert pool.conn.log == []


@pytest.mark.parametrize("change", ["no_row", "not_local", "file_gone"])
async def test_a_valid_link_to_a_missing_file_is_not_found(stored_file, change):
    row = {"no_row": None, "not_local": {**stored_file, "storage_backend": "s3"},
           "file_gone": {**stored_file, "storage_key": "gone.txt"}}[change]
    response, _pool = await _content(row, *sign_download(str(ATTACHMENT)))
    assert response.status_code == 404, response.text


async def test_links_stop_working_when_support_is_switched_off(stored_file, monkeypatch):
    signed = sign_download(str(ATTACHMENT))
    monkeypatch.setenv("SUPPORT_ENABLED", "false")
    response, pool = await _content(stored_file, *signed)
    assert response.status_code == 404 and pool.conn.log == []


# ---- 32 and 33. staff console ----------------------------------------------

def _article_row():
    now = datetime.now(timezone.utc)
    return {"id": uuid4(), "slug": "billing", "title": "Billing", "section": "", "body_md": "Body",
            "category": "billing", "source": "staff", "url": "https://example.com/help/billing",
            "published": True, "updated_by": None, "created_at": now, "updated_at": now}


def _metric_rules():
    return [
        ("FROM support_conversations", {"total": 5, "solved": 1, "ended": 4}),
        ("percentile_cont", {"created": 3, "median_first_seconds": 90.0, "avg_csat": 4.5}),
        ("GROUP BY priority", [{"priority": "high", "n": 2}]),
        ("FROM support_ticket_events", 1),
    ]


async def test_staff_article_list_passes_the_filters_and_returns_the_rows():
    user = account(role="platform_admin", tenant_id=None)
    pool = FakePool(*admin_rules(user.id), ("FROM support_kb_articles", [_article_row()]))
    response = await call(_app(admin.admin_router, user, pool), "GET", ARTICLES,
                          params={"q": " bill ", "source": "staff", "published": "true"})
    assert response.status_code == 200, response.text
    [item] = response.json()["items"]
    assert (item["slug"], item["title"], item["published"]) == ("billing", "Billing", True)
    [(_sql, args)] = pool.conn.statements("FROM support_kb_articles")
    assert args == ("staff", True, "bill")


async def test_staff_metrics_are_computed_from_the_counts():
    user = account(role="platform_admin", tenant_id=None)
    pool = FakePool(*admin_rules(user.id), *_metric_rules())
    response = await call(_app(admin.admin_router, user, pool), "GET", METRICS)
    assert response.status_code == 200, response.text
    assert response.json() == {
        "days": 7, "conversations": 5, "bot_solved_pct": 25.0, "tickets_created": 3,
        "open_by_priority": {"urgent": 0, "high": 2, "normal": 0, "low": 0}, "sla_breaches": 1,
        "median_first_response_minutes": 1.5, "avg_csat": 4.5,
    }
    [(_sql, (since,))] = pool.conn.statements("FROM support_conversations")
    assert 6.9 < (datetime.now(timezone.utc) - since).total_seconds() / 86400 <= 7.1


@pytest.mark.parametrize("days", [7, 30])
async def test_staff_metrics_accept_the_period_the_console_sends(days):
    user = account(role="platform_admin", tenant_id=None)
    pool = FakePool(*admin_rules(user.id), *_metric_rules())
    response = await call(_app(admin.admin_router, user, pool), "GET", METRICS, params={"days": days})
    assert response.status_code == 200, response.text
    assert response.json()["days"] == days


@pytest.mark.parametrize("url", [ARTICLES, METRICS])
@pytest.mark.parametrize("user,expected", [(None, 401), (account(role="tenant_admin"), 403)])
async def test_staff_console_refuses_non_staff(url, user, expected):
    pool = FakePool()
    response = await call(_app(admin.admin_router, user, pool), "GET", url)
    assert response.status_code == expected, response.text
    assert pool.conn.log == []


@pytest.mark.parametrize("url,table", [(ARTICLES, "FROM support_kb_articles"), (METRICS, "FROM support_")])
async def test_staff_console_rechecks_the_admin_role_in_the_database(url, table):
    """A still-valid token for a demoted admin reads nothing."""
    user = account(role="platform_admin", tenant_id=None)
    pool = FakePool(*admin_rules(user.id, role="user"))
    response = await call(_app(admin.admin_router, user, pool), "GET", url)
    assert response.status_code == 403, response.text
    assert not pool.conn.statements(table)


@pytest.mark.parametrize("url", [ARTICLES, METRICS])
async def test_staff_console_database_failure_is_a_retryable_503(url):
    user = account(role="platform_admin", tenant_id=None)
    pool = FakePool(*admin_rules(user.id), ("FROM support_", asyncpg.PostgresError("synthetic")))
    response = await call(_app(admin.admin_router, user, pool), "GET", url)
    assert response.status_code == 503, response.text
    assert response.json()["detail"]["code"] == "support_unavailable"


async def test_staff_metrics_accept_only_the_two_supported_periods():
    pool = FakePool()
    user = account(role="platform_admin", tenant_id=None)
    response = await call(_app(admin.admin_router, user, pool), "GET", METRICS, params={"days": 3})
    assert response.status_code == 422 and pool.conn.log == []
