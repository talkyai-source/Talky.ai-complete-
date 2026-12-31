"""A full plan is named to the customer wherever a campaign can be added or started."""
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from asyncpg import CheckViolationError, ForeignKeyViolationError
from fastapi import FastAPI, HTTPException
import httpx
import pytest

from app.api.v1 import dependencies
from app.api.v1.endpoints import call_limits, campaigns
from app.core.error_handlers import register_error_handlers
from app.domain.services.appsumo.messages import LIMIT_MESSAGES
from app.domain.services.campaign_service import CampaignError
from app.infrastructure.assistant.tools import campaign_create
from app.infrastructure.assistant.tools.tool_errors import tool_error_text

FALLBACK = "Could not start the campaign."


def _fault(text):
    error = CheckViolationError(text)
    error.message = text
    return error


@pytest.mark.asyncio
@pytest.mark.parametrize("fault,status,code", [
    (_fault("deal_campaigns"), 409, "deal_campaigns"),
    (_fault("license_revoked"), 409, "license_revoked"),
    (_fault("some_other_rule"), 503, "service_unavailable"),
    (RuntimeError("deal_campaigns"), 503, "service_unavailable"),
])
async def test_duplicate_names_a_full_plan_and_nothing_else(monkeypatch, fault, status, code):
    async def refuse(*args, **kwargs):
        raise fault

    monkeypatch.setattr(campaigns, "duplicate_campaign_snapshot", refuse)
    app = FastAPI()
    user = dependencies.CurrentUser(id=str(uuid4()), tenant_id=str(uuid4()), email="a@example.com", role="tenant_admin")
    app.dependency_overrides[dependencies.get_current_user] = lambda: user
    app.dependency_overrides[dependencies.get_db_client] = lambda: SimpleNamespace(pool=None)
    app.dependency_overrides[dependencies.get_audit_logger] = lambda: None
    app.dependency_overrides[campaigns.rate_limit_dependency] = lambda: None
    monkeypatch.setattr("app.core.container.get_db_pool_from_container", lambda: None)
    register_error_handlers(app)
    app.include_router(campaigns.router, prefix="/api/v1")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        answer = await client.post(f"/api/v1/campaigns/{uuid4()}/duplicate")
    assert (answer.status_code, answer.json()["error"]["code"]) == (status, code)
    if status == 409:
        assert answer.json()["error"]["message"] == LIMIT_MESSAGES[code]


def test_assistant_names_a_full_plan_behind_a_wrapped_failure():
    wrapped = CampaignError("Failed to start campaign")
    wrapped.__cause__ = _fault("deal_agents")
    assert tool_error_text(wrapped, FALLBACK, tool="start_campaign") == LIMIT_MESSAGES["deal_agents"]
    for other in (_fault("some_other_rule"), RuntimeError("deal_agents")):
        assert tool_error_text(other, FALLBACK, tool="start_campaign") == FALLBACK


@pytest.mark.asyncio
@pytest.mark.parametrize("text,expected", [
    ("deal_campaigns", LIMIT_MESSAGES["deal_campaigns"]),
    ("relation deal_campaigns is missing", "Could not create the campaign."),
])
async def test_assistant_create_names_a_full_plan(monkeypatch, text, expected):
    from tests.unit.assistant.test_campaign_create import _CORE, _InsertCaptureDB, _LEAD_GEN_EXTRAS

    monkeypatch.setattr(campaign_create, "_resolve_provider_and_voice",
                        AsyncMock(return_value={"provider": "cartesia", "voice_id": "voice-1"}))

    class Full(_InsertCaptureDB):
        def table(self, name):
            inner = super().table(name)
            if name == "campaigns":
                inner.insert = lambda payload: SimpleNamespace(execute=lambda: SimpleNamespace(data=None, error=text))
            return inner

    result = await campaign_create.create_campaign("t1", Full(), **_CORE, **_LEAD_GEN_EXTRAS, confirm=True)
    assert result == {"error": expected}


@pytest.mark.asyncio
async def test_limits_for_an_unknown_partner_are_not_found(monkeypatch):
    class Conn:
        async def execute(self, *args):
            return "SELECT 1"

        async def fetchrow(self, sql, *args):
            if "INSERT INTO partner_limits" in sql:
                raise ForeignKeyViolationError("partner_limits_partner_id_fkey")
            return None

    @asynccontextmanager
    async def acquire(pool, tenant):
        yield Conn()

    monkeypatch.setattr(call_limits, "acquire_with_tenant", acquire)
    with pytest.raises(HTTPException) as refused:
        await call_limits.update_partner_limits(
            uuid4(), call_limits.PartnerLimitsSchema(max_tenants=5), None, SimpleNamespace(pool=None),
            SimpleNamespace(lock_transaction=AsyncMock()))
    assert (refused.value.status_code, refused.value.detail) == (404, "Partner not found")
