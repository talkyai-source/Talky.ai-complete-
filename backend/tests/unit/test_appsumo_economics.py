"""Synthetic projections are statements about arithmetic only, never approved terms."""
from __future__ import annotations

import hashlib
import json
from decimal import Decimal, localcontext

import pytest

from app.domain.services.appsumo.catalog import DealTier
from app.domain.services.appsumo.economics import project
from app.domain.services.appsumo.licenses import DealError
from scripts import appsumo_economics as operator
from tests.unit.test_appsumo_catalog import terms


def _files(**overrides):
    plan = DealTier(**terms()).model_dump(mode="json")
    offer = json.dumps({"product_id": 17, "versions": [plan]}).encode()
    row = {"version": plan["version"], "sold": 10, "price_usd": "100", "refund_fraction": "0.2",
           "minutes_per_refund": 5, "representative_minutes": 20, "high_minutes": 100,
           "topup_net_usd_per_minute": "0.10"}
    data = {
        "product_id": 17, "catalog_sha256": hashlib.sha256(offer).hexdigest(),
        "currency": "USD", "sale_at": "2026-01-31T22:00:00Z", "horizon_months": 12,
        "payout_delay_days": 28, "seller_fraction": "0.50", "fee_per_sale_usd": "1",
        "fee_per_refund_usd": "1", "onboarding_per_sale_usd": "2", "fixed_monthly_usd": "5",
        "support_per_active_month_usd": "2", "hosting_per_active_month_usd": "1",
        "cost_per_minute_usd": {"stt": "0.01", "llm": "0.01", "tts": "0.01",
                               "realtime": "0", "carrier": "0.02", "other": "0"},
        "tiers": [row],
    }
    data.update(overrides)
    return offer, data


def _replace(offer, data):
    raw = json.dumps(offer).encode()
    data["catalog_sha256"] = hashlib.sha256(raw).hexdigest()
    return raw


def _run(pair):
    return project(pair[0], json.dumps(pair[1]).encode())


def test_costs_refund_exposure_and_exact_anniversary_payout():
    report = _run(_files())
    assert report["scope"] == "projection_only" and report["payout_date"] == "2026-02-28"
    assert report["service_months_through_payout"] == 2
    assert report["cost_per_minute_usd"] == "0.05"
    typical = report["scenarios"]["representative"]
    assert typical["gross_usd"] == "1000" and typical["gross_refunds_usd"] == "200"
    assert typical["seller_payout_usd"] == "400" and typical["upfront_usd"] == "32.5"
    assert typical["monthly_cost_usd"] == "37" and typical["monthly_topup_receipts_usd"] == "0"
    assert typical["cash_required_through_payout_ignoring_topups_usd"] == "106.5"
    assert typical["whole_months_funded_from_proceeds"] == 9
    assert typical["horizon_cost_usd"] == "476.5" and typical["horizon_cash_after_settled_payouts_usd"] == "-76.5"
    assert typical["tiers"][0]["horizon_contribution_before_fixed_usd"] == "-16.5"
    high = report["scenarios"]["high"]
    assert high["monthly_cost_usd"] == "69" and high["monthly_topup_receipts_usd"] == "32"
    assert high["monthly_net_burn_usd"] == "37"
    assert high["cash_required_through_payout_ignoring_topups_usd"] == "170.5"
    full = report["scenarios"]["all_included_no_topups"]
    assert full["monthly_cost_usd"] == "53" and full["monthly_topup_receipts_usd"] == "0"
    assert full["whole_months_funded_from_proceeds"] == 6


@pytest.mark.parametrize("delay,months,cash", [(0, 1, "330.5"), (27, 1, "330.5"), (28, 2, "-69.5"),
                                               (58, 2, "-69.5"), (59, 3, "-69.5")])
def test_cash_timing_uses_original_month_end_and_marks_unsettled_payouts(delay, months, cash):
    report = _run(_files(horizon_months=1, payout_delay_days=delay))
    assert report["service_months_through_payout"] == months
    assert report["horizon_end_exclusive"] == "2026-02-28"
    sample = report["scenarios"]["representative"]
    assert sample["horizon_cash_after_settled_payouts_usd"] == cash
    assert sample["horizon_balance_including_pending_payout_usd"] == "330.5"


def test_allocated_overhead_is_counted_once_and_all_retained_buyers_stay_active():
    raw, data = _files(horizon_months=1200)
    catalog = json.loads(raw)
    catalog["versions"].append(dict(catalog["versions"][0], tier=2, version="second"))
    data["tiers"].append(dict(data["tiers"][0], version="second", refund_fraction="0.125"))
    raw = _replace(catalog, data)
    with localcontext() as ctx:
        ctx.prec = 4
        sample = _run((raw, data))["scenarios"]["representative"]
    assert sample["monthly_cost_usd"] == "72"
    assert sample["tiers"][1]["expected_refunds"] == "1.25"
    total = sum(Decimal(x["horizon_contribution_before_fixed_usd"]) for x in sample["tiers"])
    assert total - Decimal("6000") == Decimal(sample["horizon_cash_after_settled_payouts_usd"])


def test_no_repeat_distribution_and_refunds_cannot_create_a_second_loss_of_gross_price():
    raw, data = _files()
    data["tiers"][0]["refund_fraction"] = "1"
    scenario = _run((raw, data))["scenarios"]["high"]
    assert scenario["seller_payout_usd"] == scenario["monthly_topup_receipts_usd"] == "0"
    assert scenario["horizon_cash_after_settled_payouts_usd"] == "-102.5"
    assert scenario["whole_months_funded_from_proceeds"] == 0
    data["tiers"][0].update(refund_fraction="0", topup_net_usd_per_minute="1")
    scenario = _run((raw, data))["scenarios"]["high"]
    assert scenario["monthly_net_burn_usd"] == "-315" and scenario["whole_months_funded_from_proceeds"] is None


@pytest.mark.parametrize("field,value", [
    ("currency", "EUR"), ("sale_at", "2026-01-20T23:59:59"), ("sale_at", "2024-11-11T11:11:11Z"),
    ("sale_at", 1762011224), ("sale_at", "9999-11-11T11:11:11Z"), ("seller_fraction", "1.01"),
    ("seller_fraction", "0"), ("seller_fraction", "1e-2"), ("seller_fraction", "0.1\n"),
    ("seller_fraction", True), ("seller_fraction", 0.1), ("fee_per_sale_usd", "-1"),
    ("fee_per_sale_usd", "0.0000000005"), ("fixed_monthly_usd", "NaN"), ("product_id", 18),
    ("horizon_months", False), ("payout_delay_days", 3651), ("payout_delay_days", -2),
    ("tiers", []), ("catalog_sha256", "a" * 64), ("other", "private"),
])
def test_invalid_assumptions_never_produce_forecasts(field, value):
    with pytest.raises(DealError):
        _run(_files(**{field: value}))


@pytest.mark.parametrize("changes", [
    {"price_usd": "0"}, {"sold": 0}, {"version": "not-listed"}, {"minutes_per_refund": 61},
    {"high_minutes": 19}, {"topup_net_usd_per_minute": "0"}, {"refund_fraction": "1.1"},
])
def test_reject_impossible_tier_or_unpriced_excess(changes):
    raw, data = _files()
    data["tiers"][0].update(changes)
    with pytest.raises(DealError):
        _run((raw, data))


def test_bind_to_active_versions_and_prohibit_topups_on_excluded_tier():
    raw, data = _files()
    catalog = json.loads(raw)
    first = catalog["versions"][0]
    catalog["versions"].append(dict(first, version="second", effective_from="2026-01-20T00:00:00Z",
                                    allow_topups=False))
    raw = _replace(catalog, data)
    with pytest.raises(DealError):
        _run((raw, data))
    data["tiers"][0].update(version="second", high_minutes=61, topup_net_usd_per_minute="0")
    with pytest.raises(DealError):
        _run((raw, data))
    data["tiers"][0].update(high_minutes=60)
    assert _run((raw, data))["scenarios"]["high"]["monthly_cost_usd"] == "53"
    data["tiers"] *= 2
    with pytest.raises(DealError):
        _run((raw, data))


def test_reject_duplicate_fields_or_empty_cost_basis():
    raw, data = _files()
    with pytest.raises(DealError):
        project(raw, b'{"product_id":17,' + json.dumps(data).encode()[1:])
    data["cost_per_minute_usd"] = dict.fromkeys(data["cost_per_minute_usd"], "0")
    with pytest.raises(DealError, match="missing_minute_cost"):
        _run((raw, data))


def test_cli_works_offline_and_never_echoes_private_or_bad_inputs(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("DATABASE_URL", raising=False)
    raw, data = _files()
    offer = tmp_path / "offer"
    cost = tmp_path / "assumptions"
    offer.write_bytes(raw)
    cost.write_text(json.dumps(data), encoding="utf-8")
    args = ["--catalog", str(offer), "--assumptions", str(cost)]
    assert operator.main(args) == 0
    assert json.loads(capsys.readouterr().out)["assumptions_sha256"] == hashlib.sha256(cost.read_bytes()).hexdigest()
    cost.write_text(json.dumps(dict(data, internal="confidential")), encoding="utf-8")
    assert operator.main(args) == 2
    err = capsys.readouterr()
    assert not err.out and "confidential" not in err.err and "assumptions" in err.err
