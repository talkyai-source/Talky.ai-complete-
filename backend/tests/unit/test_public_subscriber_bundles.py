from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException

from app.api.v1.endpoints import plans
from app.domain.services import billing_mode


@pytest.mark.parametrize(("mode", "enabled"), [("disabled", False), ("test", True), ("mock", False), ("live", False)])
async def test_public_subscriber_bundles_do_not_offer_closed_or_nonlive_prices(monkeypatch, mode, enabled):
    monkeypatch.setattr(billing_mode, "get_billing_mode", lambda: mode)
    monkeypatch.setenv("BILLING_TOPUPS_LIVE_ENABLED", str(enabled))
    assert await plans.subscriber_bundles(pool=None) == []


async def test_public_subscriber_bundles_use_checkout_packages_and_only_publish_price_fields(monkeypatch):
    monkeypatch.setattr(billing_mode, "get_billing_mode", lambda: "live")
    monkeypatch.setenv("BILLING_TOPUPS_LIVE_ENABLED", "true")
    valid = dict(code="sample", minutes=225, price_cents=8190, currency="usd",
                 audience="subscriber", name="Internal label", expires_days=None)
    packages = AsyncMock(return_value=[
        {**valid, "code": "legacy_expiring", "expires_days": 30},
        {**valid, "code": "unsupported_currency", "currency": "ZZZ"},
        {**valid, "code": "zero_price", "price_cents": 0},
        valid,
    ])
    monkeypatch.setattr(plans.TopupService, "packages", packages)
    result = await plans.subscriber_bundles(pool=None)
    packages.assert_awaited_once_with("subscriber")
    assert [row.model_dump() for row in result] == [
        dict(code="sample", minutes=225, price_cents=8190, currency="usd", currency_exponent=2)
    ]
    packages.side_effect = RuntimeError("unavailable")
    with pytest.raises(HTTPException) as exc:
        await plans.subscriber_bundles(pool=None)
    assert exc.value.status_code == 503


@pytest.mark.parametrize("enabled", [False, True])
async def test_payg_prices_remain_readable_and_the_offer_reports_actual_availability(monkeypatch, enabled):
    conn = AsyncMock()
    conn.fetchrow.return_value = {"id": "payg", "features": []}
    valid = {"code": "prepaid", "name": "Prepaid", "minutes": 20, "price_cents": 800,
             "currency": "usd", "expires_days": None}
    conn.fetch.return_value = [
        {**valid, "code": "legacy_expiring", "expires_days": 30},
        {**valid, "code": "unsupported_currency", "currency": "ZZZ"},
        {**valid, "code": "zero_price", "price_cents": 0},
        valid,
    ]

    @asynccontextmanager
    async def acquire(pool, tenant_id):
        yield conn

    monkeypatch.setattr(plans, "acquire_with_tenant", acquire)
    monkeypatch.setattr(billing_mode, "get_billing_mode", lambda: "live")
    monkeypatch.setenv("BILLING_TOPUPS_LIVE_ENABLED", str(enabled))
    result = await plans.pay_as_you_go(pool=None)
    assert result["checkout_available"] is enabled
    assert result["packages"] == [{"code": "prepaid", "name": "Prepaid", "minutes": 20, "price_cents": 800,
                                   "currency": "usd", "currency_exponent": 2, "price_per_minute_cents": 40}]
    assert conn.fetch.await_args.args[1] == "payg"
    assert "expires_days" in conn.fetch.await_args.args[0]

    conn.fetch.return_value = [{**valid, "expires_days": 1}]
    with pytest.raises(HTTPException) as exc:
        await plans.pay_as_you_go(pool=None)
    assert exc.value.status_code == 404
    assert exc.value.detail == "Pay as you go is not offered."
