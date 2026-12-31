"""Test the actual signed endpoint offline without any partner credentials."""
import hashlib
import hmac
import json
import secrets
import time
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.api.v1.endpoints import appsumo as routes
from app.core.config import Settings
from app.core.log_redact import scrub_text
from app.core.security.csrf import CSRFMiddleware
from app.domain.services.appsumo import webhook as hook
from app.domain.services.appsumo.catalog import UnmappedPlan
from app.domain.services.appsumo.licenses import DealError, fingerprint

PATH = "/api/v1/billing/appsumo/webhooks"


def _payload(**changes):
    return {
        "event": "activate", "license_key": str(uuid4()), "license_status": "inactive",
        "event_timestamp": 1767225601000, "created_at": 1767225600000, "tier": 1,
        "partner_plan_name": "Sample 1", "unit_quantity": 1, **changes,
    }


def _sign(raw, signing_material, stamp=None):
    stamp = str(time.time_ns() // 1_000_000 if stamp is None else stamp)
    mac = hmac.new(signing_material.encode(), stamp.encode() + raw, hashlib.sha256)
    return {"X-Appsumo-Timestamp": stamp, "X-Appsumo-Signature": mac.hexdigest()}


@pytest.fixture
def site(monkeypatch):
    app = FastAPI()
    app.add_middleware(CSRFMiddleware, allowed_origins=["https://example.invalid"])
    app.include_router(routes.router, prefix="/api/v1")
    signing_material = secrets.token_urlsafe(32)
    settings = Settings(_env_file=None, appsumo_enabled=True, appsumo_product_id=9,
                        appsumo_private_key=SecretStr(signing_material))
    app.dependency_overrides[routes.get_settings] = lambda: settings
    pool = object()
    app.dependency_overrides[routes.get_db_pool] = lambda: pool
    calls = []

    @asynccontextmanager
    async def acquire(source, tenant, **opts):
        assert tenant is None and source is pool
        calls.append("begin")
        yield None
        calls.append("commit")

    apply = AsyncMock(return_value="applied")
    monkeypatch.setattr(routes, "acquire_with_tenant", acquire)
    monkeypatch.setattr(routes, "apply_change", apply)
    with TestClient(app, base_url="https://example.invalid") as client:
        yield SimpleNamespace(client=client, signing_material=signing_material, apply=apply, calls=calls, settings=settings)


def _post(site, body, **kwargs):
    raw = body if isinstance(body, bytes) else json.dumps(body, indent=2).encode()
    return site.client.post(PATH, content=raw, headers=_sign(raw, site.signing_material, **kwargs))


def test_raw_signature_and_event_time_survive_delivery_retry(site):
    payload = _payload()
    response = _post(site, payload)
    assert response.status_code == 200 and response.json() == {"success": True, "event": "activate"}
    first = site.apply.await_args.args[1]
    assert first.event_ms == payload["created_at"]
    assert first.fingerprint == fingerprint(payload["license_key"])
    assert payload["license_key"] not in response.text
    site.apply.return_value = "duplicate"
    second = _post(site, {**payload, "event_timestamp": payload["event_timestamp"] + 2000})
    assert second.json() == response.json()
    assert site.apply.await_args.args[1].receipt() == first.receipt()
    assert site.calls == ["begin", "commit", "begin", "commit"]


@pytest.mark.parametrize("event", ["purchase", "activate", "deactivate", "upgrade", "downgrade",
                                   "migrate", "renewed", "past_due"])
def test_signed_partner_test_payload_does_not_touch_accounts(site, event):
    response = _post(site, {"event": event, "license_key": str(uuid4()), "test": True, "tier": 1})
    assert response.status_code == 200 and response.json() == {"success": True, "event": event}
    assert not site.calls


@pytest.mark.parametrize("delta,status", [
    (-600_000, 401), (-300_001, 401), (-300_000, 200), (300_000, 200), (300_001, 401),
])
def test_delivery_window_is_symmetric_and_in_milliseconds(site, monkeypatch, delta, status):
    now = 1777225600000
    monkeypatch.setattr(hook.time, "time_ns", lambda: now * 1_000_000)
    assert _post(site, _payload(), stamp=now + delta).status_code == status
    assert bool(site.calls) is (status == 200)


def test_authentication_precedes_parsing_and_test_traffic_needs_a_signature(site):
    raw = json.dumps(_payload(test=True)).encode()
    valid = _sign(raw, site.signing_material)
    for body, headers in (
        (raw, {}), (b"{", valid), (raw + b"\n", valid), (raw, _sign(raw, secrets.token_urlsafe(32))),
        (raw, _sign(raw, site.signing_material, "not-a-time")),
        (raw, [*valid.items(), ("x-appsumo-timestamp", valid["X-Appsumo-Timestamp"])]),
        (raw, [*valid.items(), ("X-Appsumo-Signature", valid["X-Appsumo-Signature"])]),
        (raw, {**valid, "X-Appsumo-Signature": "A" * 64}),
    ):
        assert site.client.post(PATH, content=body, headers=headers).status_code == 401
    assert not site.calls


@pytest.mark.parametrize("change", [
    {"created_at": True}, {"created_at": 1.5}, {"created_at": None}, {"tier": True},
    {"tier": 0}, {"license_key": "bad"}, {"event": "upgrade"}, {"test": "true"},
    {"product_id": 10}, {"partner_plan_name": "\n"}, {"prev_license_key": str(uuid4())},
])
def test_invalid_delivery_is_never_applied(site, change):
    assert _post(site, _payload(**change)).status_code == 400
    assert not site.calls


@pytest.mark.parametrize("change", [
    {"event": "migrate"}, {"subscription": {}}, {"unit_quantity": 2},
    {"parent_license_key": str(uuid4())}, {"event": "renewed"}, {"event": "past_due"},
])
def test_unapproved_offers_require_review(site, change):
    assert _post(site, _payload(**change)).status_code == 503
    assert not site.calls


def test_duplicate_json_keys_oversized_bodies_and_bad_encodings(site):
    for body in (b'{"event":"activate","test":false,"test":true}', b'{"event":NaN}', b'[]', b'\xff'):
        assert _post(site, body).status_code == 400
    assert _post(site, b"x" * (hook.MAX_BYTES + 1)).status_code == 413
    assert not site.calls


def test_disabled_and_incomplete_configuration_fail_closed(site):
    site.settings.appsumo_enabled = False
    assert _post(site, _payload()).status_code == 404
    site.settings.appsumo_enabled = True
    site.settings.appsumo_private_key = None
    assert _post(site, _payload()).status_code == 503
    assert not site.calls


def test_explicit_signature_route_keeps_its_neighbors_protected(site):
    for path in (PATH + "/other", PATH + "/", "/api/v1/billing/appsumo/claim", "/api/v1/billing/appsumo/resume"):
        assert site.client.post(path).status_code == 403


def test_durable_acknowledgement_and_log_privacy(site, monkeypatch, caplog):
    caplog.set_level("INFO", logger=routes.logger.name)
    private_detail = secrets.token_urlsafe()
    payload = _payload()
    ref = "ref=" + hook.key_digest(payload["license_key"]).hex()[:8]
    for failure in (RuntimeError(private_detail), UnmappedPlan(private_detail), DealError("missing_predecessor")):
        site.apply.side_effect = failure
        response = _post(site, payload)
        assert response.status_code == 503 and private_detail not in response.text
    assert "commit" not in site.calls
    assert f"AppSumo event not applied reason=unmapped_plan {ref}" in caplog.text
    site.apply.side_effect = None
    assert _post(site, payload).status_code == 200
    assert f"result={site.apply.return_value} {ref}" in caplog.text
    # A message that cannot be read names no license.
    caplog.clear()
    assert _post(site, _payload(license_key="not-a-key")).status_code == 400
    assert "not applied reason=invalid_reference" in caplog.text and "ref=" not in caplog.text

    @asynccontextmanager
    async def commit_failure(*args, **kwargs):
        yield None
        raise RuntimeError(private_detail)

    monkeypatch.setattr(routes, "acquire_with_tenant", commit_failure)
    assert _post(site, payload).status_code == 503
    for marker in (payload["license_key"], site.signing_material, private_detail):
        assert marker not in caplog.text


def test_partner_credentials_are_redacted_in_access_logs():
    marker = secrets.token_urlsafe()
    for probe in (
        "GET /api/v1/auth/appsumo/callback?iss=example&state=" + marker + "&code=" + marker + " HTTP/1.1",
        "GET /api/v1/auth/appsumo/redeem?appsumo_redemption=" + marker,
        "GET /api/v1/auth/appsumo/callback/?code=" + marker,
        "GET https://appsumo.com/oauth2/authorize?nonce=" + marker,
        "code_verifier=" + marker, "code_challenge=" + marker,
        "logout_token=" + marker,
        "X-Appsumo-Signature: " + marker, "appsumo_private_key=" + marker,
        '{"license_key":"' + marker + '"}', "appsumo_redemption=" + marker,
        "__Host-talklee-as-session=" + marker, "__Host-talklee-as-claim=" + marker,
    ):
        assert marker not in scrub_text(probe)


def test_lifetime_change_compares_uuid_references_without_relying_on_license_status():
    prev = str(uuid4())
    delivery = hook.parse_delivery(json.dumps(_payload(
        event="upgrade", prev_license_key=prev, license_status="inactive")).encode(), 9)
    assert delivery.change.previous == fingerprint(prev)
    assert delivery.change.kind == "upgrade"
    with pytest.raises(DealError, match="unsupported_offer"):
        hook.parse_delivery(json.dumps(_payload(
            event="downgrade", license_key=prev, prev_license_key=prev.upper())).encode(), 9)
