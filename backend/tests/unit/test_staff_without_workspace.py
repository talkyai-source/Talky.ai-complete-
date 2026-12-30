"""A staff account has no workspace: customer functions refuse it before any read or write."""
import importlib
import inspect
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import ask_ai_ws
from app.api.v1.workspace_required import WORKSPACE_REQUIRED, require_workspace

FUNCTIONS = {
    "analytics": ["get_best_time_to_call", "get_retry_effectiveness", "get_call_analytics",
                  "get_call_analytics_by_campaign"],
    "dashboard": ["get_dashboard_summary"],
    "calls": ["list_calls", "get_call_transcript", "get_call_events", "get_call_legs"],
    "lead_details": ["preview_import"],
    "contact_lists": ["list_contact_lists"],
    "campaigns": ["get_minutes_status", "list_campaign_contacts"],
    "contacts": ["bulk_import_contacts"],
    "contact_permission_confirm": ["get_contact_permission_summary", "confirm_ungrouped_permission"],
    "billing": ["create_checkout_session", "get_checkout_attempt", "get_subscription",
                "create_portal_session", "cancel_subscription", "get_usage_summary", "list_invoices",
                "get_daily_usage", "get_invoice", "get_overage_alerts", "get_adjustments"],
    "billing_paypal_subscriptions": ["create_paypal_plan_checkout", "get_paypal_plan_attempt"],
    "meetings": ["get_availability", "create_meeting"],
    "connectors": ["authorize_connector_by_type", "authorize_connector"],
}
CASES = [(module, name) for module, names in FUNCTIONS.items() for name in names]


class Untouchable:
    """Stands in for the database, services and request data; records any use."""

    def __init__(self):
        self.used = []

    def __getattr__(self, name):
        self.used.append(name)
        raise RuntimeError(f"used {name}")


async def call(module, name, tenant_id):
    function = getattr(importlib.import_module(f"app.api.v1.endpoints.{module}"), name)
    other = Untouchable()
    user = SimpleNamespace(
        id="22222222-2222-4222-8222-222222222222", tenant_id=tenant_id, email="person@example.com",
        role="platform_admin" if tenant_id is None else "tenant_admin",
    )
    arguments = {
        parameter: user if parameter in ("current_user", "user") else other
        for parameter in inspect.signature(function).parameters
    }
    await function(**arguments)
    return other


@pytest.mark.parametrize("module,name", CASES)
async def test_staff_account_gets_one_clear_refusal_and_nothing_is_touched(module, name, monkeypatch):
    from app.core import db_utils

    def no_database(*args, **kwargs):
        raise AssertionError("a staff account reached the database")

    endpoint = importlib.import_module(f"app.api.v1.endpoints.{module}")
    monkeypatch.setattr(db_utils, "acquire_with_tenant", no_database)
    if hasattr(endpoint, "acquire_with_tenant"):
        monkeypatch.setattr(endpoint, "acquire_with_tenant", no_database)
    with pytest.raises(HTTPException) as refusal:
        await call(module, name, None)
    assert (refusal.value.status_code, refusal.value.detail) == (403, WORKSPACE_REQUIRED)


@pytest.mark.parametrize("module,name", CASES)
async def test_customer_account_gets_past_the_workspace_check(module, name):
    try:
        await call(module, name, "11111111-1111-4111-8111-111111111111")
    except HTTPException as exc:
        assert exc.detail != WORKSPACE_REQUIRED
    except Exception:
        pass  # the stand-ins failing means the function's own code ran


def test_helper_returns_the_workspace_as_text():
    assert require_workspace(SimpleNamespace(tenant_id="abc")) == "abc"
    for missing in (None, ""):
        with pytest.raises(HTTPException):
            require_workspace(SimpleNamespace(tenant_id=missing))


async def test_greeting_without_a_voice_key_is_unavailable_not_a_server_error(monkeypatch):
    from app.domain.services import credential_resolver

    async def no_key(*args, **kwargs):
        return None

    monkeypatch.delenv("CARTESIA_API_KEY", raising=False)
    monkeypatch.setattr(credential_resolver, "get_credential_resolver",
                        lambda: SimpleNamespace(resolve=no_key))
    monkeypatch.setattr(ask_ai_ws, "_greeting_audio_cache", None)
    with pytest.raises(HTTPException) as refusal:
        await ask_ai_ws.get_greeting_audio()
    assert refusal.value.status_code == 503
    assert refusal.value.detail == "The spoken greeting is not available right now."
    assert ask_ai_ws._greeting_audio_cache is None
