"""One rule decides whether a minute bundle can be sold.

The public lists, the signed-in list and checkout used to apply three different
rules, so a hand-made database row (expiring, unsupported currency, zero
price) was shown to a signed-in customer and, at zero price, reached an order
row and a payment session. These tests pin the invariant: all three agree.
"""
from __future__ import annotations

import pytest

from app.api.v1.endpoints import billing_topups as topups_ep
from app.api.v1.endpoints import plans
from app.domain.services.paypal_topups import PayPalTopupService
from app.domain.services.topup_sellable import sellable, unsellable_reason
from app.domain.services.topup_service import TopupError, TopupService
from tests.unit.test_billing_purchase_availability import TEAM, production_test_mode  # noqa: F401
from tests.unit.test_topup_service import FakePool, make_store

TENANT = "11111111-1111-1111-1111-111111111111"
GOOD = dict(code="sample", name="Internal label", minutes=225, price_cents=8190,
            currency="usd", audience="subscriber", expires_days=None)
ROWS = [
    GOOD,
    {**GOOD, "code": "legacy_expiring", "expires_days": 30},
    {**GOOD, "code": "unsupported_currency", "currency": "ZZZ"},
    {**GOOD, "code": "zero_minutes", "minutes": 0},
    {**GOOD, "code": "zero_price", "price_cents": 0},
    {**GOOD, "code": "negative_price", "price_cents": -5},
]


@pytest.mark.parametrize(("row", "verdict"), [
    (GOOD, None),
    (ROWS[1], "expires"),
    (ROWS[2], "unsupported_currency"),
    (ROWS[3], "no_minutes"),
    (ROWS[4], "not_priced"),
    (ROWS[5], "not_priced"),
])
def test_the_pure_rule(row, verdict):
    assert unsellable_reason(row) == verdict
    assert sellable(row) is (verdict is None)


def _public_codes():
    return {bundle.code for _, bundle in plans._public_bundles(ROWS)}


async def _signed_in_codes(monkeypatch):
    async def audience(_tenant_id):
        return "subscriber"

    class Service:
        async def packages(self, aud):
            return [dict(r) for r in ROWS]

    monkeypatch.setattr(topups_ep, "_purchase_audience", audience)
    monkeypatch.setattr(topups_ep, "_service", lambda: Service())
    return [p.code for p in await topups_ep.list_packages(current_user=TEAM)]


async def _checkout_accepts(row):
    pool = FakePool(make_store(package=dict(row)))
    try:
        await TopupService(pool).create_order(tenant_id=TENANT, user_id=None, package_code=row["code"])
    except TopupError:
        return False, pool
    return True, pool


async def test_signed_in_list_offers_only_the_sellable_code(production_test_mode, monkeypatch):  # noqa: F811
    assert await _signed_in_codes(monkeypatch) == ["sample"]


async def test_checkout_refuses_a_zero_price_bundle_before_any_insert():
    ok, pool = await _checkout_accepts(ROWS[4])
    assert ok is False
    assert not any("INSERT INTO topup_orders" in s for s in pool.conn.sql)


async def test_paypal_never_creates_a_provider_order_for_a_zero_price_bundle(monkeypatch):
    monkeypatch.setenv("PAYPAL_ENV", "sandbox")
    store = make_store(package=dict(ROWS[4]))
    pool = FakePool(store)
    calls = []

    class Client:
        async def create_order(self, **kw):
            calls.append(kw)
            return {}

    svc = PayPalTopupService(pool, client=Client(), topups=TopupService(pool))
    with pytest.raises(TopupError):
        await svc.start_checkout(tenant_id=TENANT, user_id=None, package_code="zero_price",
                                 audience="subscriber", billing_base="https://app.example/billing")
    # The proof is the absence of the order INSERT: the fake connection answers
    # "UPDATE 0", so the provider is unreachable here even on the old code.
    assert not any("INSERT INTO topup_orders" in s for s in pool.conn.sql)
    assert calls == []


async def test_public_list_signed_in_list_and_checkout_agree(production_test_mode, monkeypatch):  # noqa: F811
    accepted = set()
    for row in ROWS:
        ok, _ = await _checkout_accepts(row)
        if ok:
            accepted.add(row["code"])
    assert _public_codes() == set(await _signed_in_codes(monkeypatch)) == accepted == {"sample"}


async def test_an_unknown_reason_code_is_a_topup_error_not_a_key_error(monkeypatch):
    from app.domain.services import topup_service

    monkeypatch.setattr(topup_service, "unsellable_reason", lambda row: "some_future_reason")
    pool = FakePool(make_store(package=dict(GOOD)))
    with pytest.raises(TopupError, match="cannot be sold"):
        await TopupService(pool).create_order(tenant_id=TENANT, user_id=None, package_code="sample")
