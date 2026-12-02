"""Ticket create and reply routes are rate limited per signed-in user.

Real FastAPI app, the product's own 429 handler, the shared in-memory limiter
(reset before and after every test). The ticket service and the notification
senders are replaced by recorders, so a refused request can be shown to create
and send nothing.
"""
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi import FastAPI, Request
from slowapi.errors import RateLimitExceeded

from app.api.v1.dependencies import get_audit_logger, get_db_pool
from app.api.v1.endpoints.auth import limiter
from app.api.v1.endpoints.support import attachments as attachments_endpoint
from app.api.v1.endpoints.support import tickets as tickets_endpoint
from app.api.v1.endpoints.support.deps import customer_actor, file_actor, settings_dep
from app.core.error_handlers import rate_limit_exception_handler
from app.domain.services.support.ticket_service import WriteResult

CREATE_URL = "/api/v1/support/tickets"
TICKET_ID = uuid4()


@pytest.fixture(autouse=True)
def fresh_limiter():
    limiter.reset()
    yield
    limiter.reset()


class _Audit:
    async def log(self, *args, **kwargs):
        return None


class _Harness:
    def __init__(self, monkeypatch):
        self.created = 0
        self.replied = 0
        self.created_mails = 0
        self.reply_mails = 0
        self.uploaded = 0
        harness = self

        async def fake_create(pool, actor, **kwargs):
            harness.created += 1
            return WriteResult(
                {"id": str(uuid4())}, 201,
                effects={"tenant_id": "t-1", "ticket_id": str(uuid4()), "category": "billing",
                         "priority": "normal", "from_conversation": False})

        async def fake_add(pool, actor, ticket_id, **kwargs):
            harness.replied += 1
            return WriteResult({"id": str(uuid4())}, 201)

        async def mail_created(*args, **kwargs):
            harness.created_mails += 1

        async def mail_reply(*args, **kwargs):
            harness.reply_mails += 1

        monkeypatch.setattr(tickets_endpoint.tickets, "create_ticket", fake_create)
        monkeypatch.setattr(tickets_endpoint.tickets, "add_customer_message", fake_add)
        monkeypatch.setattr(tickets_endpoint.notifications, "ticket_created", mail_created)
        monkeypatch.setattr(tickets_endpoint.notifications, "customer_replied", mail_reply)
        async def fake_upload(pool, actor, **kwargs):
            harness.uploaded += 1
            return {"id": str(uuid4())}

        monkeypatch.setattr(attachments_endpoint.attachments, "upload", fake_upload)
        monkeypatch.delenv("SUPPORT_RATE_LIMIT_PER_MINUTE", raising=False)

        app = FastAPI()
        app.state.limiter = limiter
        app.add_exception_handler(RateLimitExceeded, rate_limit_exception_handler)
        app.include_router(tickets_endpoint.router, prefix="/api/v1")
        app.include_router(attachments_endpoint.router, prefix="/api/v1")

        async def actor_stand_in(request: Request):
            user = request.headers["x-test-user"]
            request.state.authenticated_user_id = user
            return SimpleNamespace(user_id=user, role="user", tenant_id="t-1", require_tenant=lambda: "t-1")

        app.dependency_overrides[customer_actor] = actor_stand_in
        app.dependency_overrides[file_actor] = actor_stand_in
        app.dependency_overrides[get_db_pool] = lambda: object()
        app.dependency_overrides[settings_dep] = lambda: SimpleNamespace(attachment_max_bytes=1024)
        app.dependency_overrides[get_audit_logger] = lambda: _Audit()
        self.app = app

    async def _post(self, url, body, user, **kwargs):
        transport = httpx.ASGITransport(app=self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t.invalid") as client:
            return await client.post(url, json=body, headers={"x-test-user": user}, **kwargs)

    async def upload(self, user="user-a"):
        return await self._post("/api/v1/support/attachments", None, user,
                                files={"file": ("a.txt", b"abc", "text/plain")})

    async def create(self, user="user-a"):
        body = {"request_id": str(uuid4()), "subject": "Billing question", "category": "billing",
                "description": "Where do I download invoices?"}
        return await self._post(CREATE_URL, body, user)

    async def reply(self, user="user-a", ticket_id=TICKET_ID):
        body = {"request_id": str(uuid4()), "body": "Any news on this?"}
        return await self._post(f"{CREATE_URL}/{ticket_id}/messages", body, user)


@pytest.fixture
def harness(monkeypatch):
    return _Harness(monkeypatch)


async def test_the_21st_create_in_an_hour_is_refused_and_creates_and_sends_nothing(harness):
    for _ in range(20):
        assert (await harness.create()).status_code == 201
    refused = await harness.create()
    assert refused.status_code == 429
    assert harness.created == 20
    assert harness.created_mails == 20


async def test_another_user_is_not_held_back_by_the_first_users_count(harness):
    for _ in range(20):
        assert (await harness.create("user-a")).status_code == 201
    assert (await harness.create("user-a")).status_code == 429
    assert (await harness.create("user-b")).status_code == 201


async def test_the_11th_reply_in_a_minute_is_refused_and_reaches_no_service(harness):
    for _ in range(10):
        assert (await harness.reply()).status_code == 201
    assert (await harness.reply()).status_code == 429
    assert harness.replied == 10
    assert harness.reply_mails == 10


async def test_the_refusal_has_the_products_standard_shape(harness):
    for _ in range(20):
        await harness.create()
    refused = await harness.create()
    assert refused.status_code == 429
    assert int(refused.headers["Retry-After"]) > 0
    error = refused.json()["error"]
    assert error["code"] == "rate_limited"
    assert error["details"]["limit"] == "20 per 1 hour"
    assert error["details"]["retry_after_seconds"] == int(refused.headers["Retry-After"])


async def test_create_and_reply_limits_are_separate(harness):
    for _ in range(20):
        assert (await harness.create()).status_code == 201
    assert (await harness.create()).status_code == 429
    assert (await harness.reply()).status_code == 201


async def test_replies_on_two_tickets_share_one_count(harness):
    first, second = uuid4(), uuid4()
    for _ in range(5):
        assert (await harness.reply(ticket_id=first)).status_code == 201
        assert (await harness.reply(ticket_id=second)).status_code == 201
    assert (await harness.reply(ticket_id=first)).status_code == 429
    assert (await harness.reply(ticket_id=second)).status_code == 429
    assert harness.replied == 10


async def test_the_same_ticket_id_in_lower_and_upper_case_shares_one_count(harness):
    ticket = uuid4()
    for i in range(10):
        written = str(ticket).upper() if i % 2 else str(ticket)
        assert (await harness.reply(ticket_id=written)).status_code == 201
    assert (await harness.reply(ticket_id=str(ticket).upper())).status_code == 429
    assert (await harness.reply(ticket_id=str(ticket))).status_code == 429
    assert harness.replied == 10


async def test_the_31st_upload_in_an_hour_is_refused_and_stores_nothing(harness):
    for _ in range(30):
        assert (await harness.upload()).status_code == 201
    refused = await harness.upload()
    assert refused.status_code == 429
    assert harness.uploaded == 30
    assert (await harness.upload("user-b")).status_code == 201
    error = refused.json()["error"]
    assert error["code"] == "rate_limited"
    assert error["details"]["limit"] == "30 per 1 hour"
    assert int(refused.headers["Retry-After"]) == error["details"]["retry_after_seconds"] > 0
