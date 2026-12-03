"""Privacy notice dismissal through the mounted auth routes."""
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
import logging
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request

from app.api.v1.dependencies import get_current_user, get_db_client, get_db_pool
from app.api.v1.endpoints import auth
from app.api.v1.endpoints.auth import privacy_notice as notice_route
from app.core.error_handlers import register_error_handlers
from tests.unit.test_legal_acceptance_gate import TENANT, USER, gate  # noqa: F401

DISMISS = "/api/v1/auth/privacy-notice/dismiss"
ME = "/api/v1/auth/me"
FIELD = "privacy_notice_dismissed_versions"
AVAILABLE = "privacy_notice_dismissals_available"
VERSION = "2026-12-23"
STAMP = datetime(2026, 12, 11, 17, 27, tzinfo=timezone.utc)


class NoticeDB:
    def __init__(self):
        self.rows = {}
        self.down = False
        self.broken_read = False
        self.aborted = False

    @asynccontextmanager
    async def acquire(self):
        if self.down:
            raise ConnectionError("synthetic private database detail")
        yield self

    @asynccontextmanager
    async def transaction(self):
        try:
            yield
            assert not self.aborted, "the outer transaction was left aborted"
        except Exception:
            self.aborted = False
            raise

    async def execute(self, sql):
        assert sql.startswith("SET LOCAL")

    async def fetchrow(self, sql, *args):
        query = " ".join(sql.lower().split())
        if "from user_profiles" in query or "from legal_acceptances" in query:
            return None
        assert "privacy_notice_dismissals" in query
        if "array_agg" in query:
            if self.broken_read:
                self.aborted = True
                raise RuntimeError("synthetic private read detail")
            assert args == (USER,)
            assert "where user_id = $1" in query
            assert "order by policy_version desc" in query and "limit 20" in query
            assert "array_agg(policy_version order by policy_version)" in query
            versions = sorted(version for user, version in self.rows if user == USER)
            return {"versions": versions[-20:]}
        user, version = args
        key = user, version
        if query.startswith("insert"):
            assert "on conflict (user_id, policy_version) do nothing" in query
            if key in self.rows:
                return None
            self.rows[key] = {"policy_version": version, "dismissed_at": STAMP}
        else:
            assert query.startswith("select") and "user_id = $1" in query and "policy_version = $2" in query
        return self.rows[key]


@pytest.fixture
def notice():
    db = NoticeDB()
    person = SimpleNamespace(id=USER, tenant_id=TENANT, email="sample@example.test",
                             name="Sample Person", business_name=None, role="user",
                             minutes_remaining=None, minutes_state="unavailable")
    app = FastAPI()
    app.include_router(auth.router, prefix="/api/v1")
    register_error_handlers(app)
    app.state.limiter = auth.limiter
    auth.limiter.reset()

    def signed_in(request: Request):
        request.state.authenticated_user_id = request.state.user_id = person.id
        return person

    app.dependency_overrides[get_current_user] = signed_in
    app.dependency_overrides[get_db_pool] = lambda: db
    app.dependency_overrides[get_db_client] = lambda: SimpleNamespace(pool=db)
    yield SimpleNamespace(db=db, app=app, person=person)
    auth.limiter.reset()


async def call(notice, method, path, **kwargs):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=notice.app),
                                 base_url="https://example.test") as client:
        return await client.request(method, path, **kwargs)


async def dismiss(notice):
    return await call(notice, "POST", DISMISS, json={"policy_version": VERSION})


@pytest.mark.parametrize("count", [0, 1, 3, 25])
async def test_me_lists_the_newest_20_versions_in_order(notice, count):
    versions = [f"2026-11-{day:02d}" for day in range(1, count + 1)]
    notice.db.rows.update({(USER, version): {} for version in reversed(versions)})
    response = await call(notice, "GET", ME)
    assert response.status_code == 200, response.text
    assert response.json()[FIELD] == versions[-20:]
    assert response.json()[AVAILABLE] is True


async def test_me_recovers_only_the_notice_query_failure(notice, caplog):
    expected = (await call(notice, "GET", ME)).json()
    expected[AVAILABLE] = False
    notice.db.broken_read = True
    response = await call(notice, "GET", ME)
    assert response.status_code == 200, response.text
    assert response.json() == expected and response.json()[FIELD] == []
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "RuntimeError" in warnings[0]
    assert "private read detail" not in caplog.text
    notice.db.broken_read = False
    assert (await call(notice, "GET", ME)).json()[AVAILABLE] is True


async def test_me_recovers_if_connection_drops_during_notice_read_and_release(notice, monkeypatch, caplog):
    notice.db.rows[USER, VERSION] = {}
    expected = (await call(notice, "GET", ME)).json()
    assert expected[FIELD] == [VERSION]
    expected[FIELD] = []
    expected[AVAILABLE] = False
    events = []
    original_read = notice.db.fetchrow

    async def read(query, *args):
        if "privacy_notice_dismissals" in query:
            events.append("read")
            raise ConnectionResetError("private read detail")
        return await original_read(query, *args)

    @asynccontextmanager
    async def acquire():
        try:
            yield notice.db
        finally:
            if events:
                events.append("release")
                raise ConnectionResetError("private release detail")

    monkeypatch.setattr(notice.db, "fetchrow", read)
    monkeypatch.setattr(notice.db, "acquire", acquire)
    response = await call(notice, "GET", ME)
    assert events == ["read", "release"]
    assert response.status_code == 200, response.text
    assert response.json() == expected
    warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING]
    assert len(warnings) == 1 and "ConnectionResetError" in warnings[0]
    assert "private read detail" not in caplog.text and "private release detail" not in caplog.text


@pytest.mark.parametrize("operation", ["profile", "legal"])
async def test_me_preserves_required_read_failures(notice, monkeypatch, operation):
    from app.domain.services import legal_acceptance

    failed = AsyncMock(side_effect=ConnectionResetError("synthetic required read unavailable"))
    if operation == "profile":
        monkeypatch.setattr(notice.db, "fetchrow", failed)
    else:
        monkeypatch.setattr(legal_acceptance, "acceptance_status", failed)
    response = await call(notice, "GET", ME)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "service_unavailable"
    failed.assert_awaited_once()


async def test_first_dismissal_returns_server_timestamp_and_logs_only_person_and_version(notice, caplog):
    with caplog.at_level(logging.INFO):
        response = await dismiss(notice)
    assert response.status_code == 200, response.text
    assert set(response.json()) == {"policy_version", "dismissed_at"}
    assert response.json()["policy_version"] == VERSION
    assert datetime.fromisoformat(response.json()["dismissed_at"]) == STAMP
    assert list(notice.db.rows) == [(USER, VERSION)]
    messages = [r.getMessage() for r in caplog.records if r.name.startswith("app.")]
    assert len(messages) == 1 and USER in messages[0] and VERSION in messages[0]
    assert not any(v in caplog.text for v in (TENANT, notice.person.email, notice.person.name))


async def test_repeating_a_dismissal_returns_the_original_time(notice):
    existing = {"policy_version": VERSION, "dismissed_at": STAMP.replace(day=1)}
    notice.db.rows[(USER, VERSION)] = existing
    response = await dismiss(notice)
    assert response.status_code == 200, response.text
    assert datetime.fromisoformat(response.json()["dismissed_at"]) == existing["dismissed_at"]
    assert notice.db.rows == {(USER, VERSION): existing}


@pytest.mark.parametrize("body", [{}, {"policy_version": "2026-13-40"}, {"policy_version": "2026-02-29"},
                                  {"policy_version": "tomorrow"}, {"policy_version": "20261223"},
                                  {"policy_version": VERSION, "user_id": USER}])
async def test_only_a_real_iso_date_is_accepted(notice, body):
    response = await call(notice, "POST", DISMISS, json=body)
    assert response.status_code == 422, response.text
    assert response.json()["error"]["code"] == "validation_error"
    assert not notice.db.rows


TODAY = date(2026, 12, 1)
WEBSITE_DATES = Path(__file__).resolve().parents[3] / "Talk-Leee/src/lib/privacy-policy-dates.ts"


@pytest.mark.parametrize("version,status", [
    ("2025-12-31", 422), ("2026-01-01", 200), ((TODAY + timedelta(days=400)).isoformat(), 200),
    ((TODAY + timedelta(days=401)).isoformat(), 422), ("9999-12-31", 422), ("0001-01-01", 422)])
async def test_only_a_version_inside_the_window_is_saved(notice, monkeypatch, version, status):
    monkeypatch.setattr(notice_route, "_today_utc", lambda: TODAY)
    response = await call(notice, "POST", DISMISS, json={"policy_version": version})
    assert response.status_code == status, response.text
    if status == 422:
        assert response.json()["error"]["code"] == "validation_error"
        assert not notice.db.rows
    else:
        assert list(notice.db.rows) == [(USER, version)]


def test_the_websites_current_version_is_inside_the_window():
    text = open(WEBSITE_DATES, encoding="utf-8").read()
    start = re.search(r'PRIVACY_POLICY_START_DATE = "(\d{4}-\d{2}-\d{2})"', text).group(1)
    days = int(re.search(r"PRIVACY_NOTICE_DAYS = (\d+)", text).group(1))
    current = (date.fromisoformat(start) + timedelta(days=days)).isoformat()
    assert notice_route.DismissNoticeRequest(policy_version=current).policy_version == current


async def test_dismiss_requires_a_signed_in_user(notice):
    del notice.app.dependency_overrides[get_current_user]
    response = await dismiss(notice)
    assert response.status_code == 401, response.text
    assert not notice.db.rows


async def test_repeated_dismissals_are_limited_per_person(notice):
    for _ in range(10):
        assert (await dismiss(notice)).status_code == 200
    limited = await dismiss(notice)
    assert limited.status_code == 429, limited.text
    assert limited.json()["error"]["code"] == "rate_limited"
    assert int(limited.headers["Retry-After"]) > 0
    notice.person.id = str(uuid4())
    assert (await dismiss(notice)).status_code == 200


async def test_database_outage_keeps_no_row_and_returns_503(notice, caplog):
    notice.db.down = True
    response = await dismiss(notice)
    assert response.status_code == 503, response.text
    assert response.json()["error"]["code"] == "service_unavailable"
    assert not notice.db.rows
    assert all(text not in caplog.text + response.text for text in
               ("private database detail", notice.person.email, notice.person.name))


async def test_unaccepted_person_can_dismiss_with_the_legal_gate_on(notice, gate):
    del notice.app.dependency_overrides[get_current_user]
    assert gate.required and gate.owed
    response = await call(notice, "POST", DISMISS, headers={"Authorization": "Bearer valid"},
                          json={"policy_version": VERSION})
    assert response.status_code == 200, response.text
    assert gate.reads == 0


def test_openapi_declares_the_dismissal_response(notice):
    schema = notice.app.openapi()
    response = schema["paths"][DISMISS]["post"]["responses"]["200"]["content"]["application/json"]["schema"]
    model = schema["components"]["schemas"][response["$ref"].split("/")[-1]]
    assert set(model["required"]) == {"policy_version", "dismissed_at"}
    assert model["properties"]["dismissed_at"]["format"] == "date-time"
