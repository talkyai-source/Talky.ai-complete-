"""Offline USD scenarios for one cohort, with no access to customer billing.

All inputs are explicit. Fractions give expected counts, including fractional
buyers. Retained buyers use the same allowance each month of the projection.
Refunds are withheld before settlement. Do not treat a projection as a payout.
"""
from __future__ import annotations

import calendar
import hashlib
import re
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal, localcontext
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field

from .catalog import DealCatalog, DealTier, PositiveCount
from .licenses import DealError
from .operations import catalog_from
from .webhook import json_object


def _amount(raw: object) -> Decimal:
    if not isinstance(raw, str) or not re.fullmatch(r"(0|[1-9][0-9]{0,9})([.][0-9]{1,9})?", raw):
        raise ValueError("Use an unsigned decimal string")
    return Decimal(raw)


Amount = Annotated[Decimal, BeforeValidator(_amount)]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Minutes = Annotated[int, Field(ge=0, le=2_147_483_647)]
ZERO = Decimal(0)


class _Inputs(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)


class _UnitCosts(_Inputs):
    stt: Amount
    llm: Amount
    tts: Amount
    realtime: Amount
    carrier: Amount
    other: Amount


class _Sales(_Inputs):
    version: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    sold: PositiveCount
    price_usd: Amount
    refund_fraction: Amount
    minutes_per_refund: Minutes
    representative_minutes: Minutes
    high_minutes: Minutes
    topup_net_usd_per_minute: Amount


class _Cohort(_Inputs):
    product_id: PositiveCount
    catalog_sha256: Digest
    currency: Literal["USD"]
    sale_at: AwareDatetime
    horizon_months: int = Field(ge=1, le=1200)
    payout_delay_days: int = Field(ge=0, le=3650)
    seller_fraction: Amount
    fee_per_sale_usd: Amount
    fee_per_refund_usd: Amount
    onboarding_per_sale_usd: Amount
    fixed_monthly_usd: Amount
    support_per_active_month_usd: Amount
    hosting_per_active_month_usd: Amount
    cost_per_minute_usd: _UnitCosts
    tiers: list[_Sales] = Field(min_length=1, max_length=500)


def _resolve(data: _Cohort, catalog: DealCatalog) -> dict[str, DealTier]:
    current = {v.version: v for v in catalog.versions if v.effective_from <= data.sale_at and
               catalog.resolve(v.partner_plan_name, v.tier, data.sale_at) == v}
    if (not 0 < data.seller_fraction <= 1 or len(data.tiers) != len(current)
            or set(current) != {s.version for s in data.tiers}):
        raise DealError("check_share_or_active_versions")
    for row in data.tiers:
        terms = current[row.version]
        if (row.price_usd <= 0 or row.refund_fraction > 1
                or row.representative_minutes > row.high_minutes
                or row.minutes_per_refund > terms.minutes
                or (not terms.allow_topups and (row.high_minutes > terms.minutes or row.topup_net_usd_per_minute))
                or (row.high_minutes > terms.minutes and not row.topup_net_usd_per_minute)):
            raise DealError("check_price_refund_or_usage")
    return current


def _month(start: date, n: int) -> date:
    year, month = divmod(start.month - 1 + n, 12)
    year += start.year
    return date(year, month + 1, min(start.day, calendar.monthrange(year, month + 1)[1]))


def _usd(value: Decimal) -> str:
    return format(value.normalize() if value else ZERO, "f")


def _scenario(data: _Cohort, terms: dict[str, DealTier], mode: str, rate: Decimal, months: int) -> dict:
    gross = refunds = upfront = credits = ZERO
    monthly = data.fixed_monthly_usd
    details = []
    for row in data.tiers:
        tier = terms[row.version]
        minutes = {"representative": row.representative_minutes, "high": row.high_minutes,
                   "all_included_no_topups": tier.minutes}[mode]
        returned = row.sold * row.refund_fraction
        active = row.sold - returned
        proceeds = row.price_usd * active * data.seller_fraction
        before = ((data.fee_per_sale_usd + data.onboarding_per_sale_usd) * row.sold
                  + returned * (data.fee_per_refund_usd + rate * row.minutes_per_refund))
        service = active * (minutes * rate + data.support_per_active_month_usd + data.hosting_per_active_month_usd)
        extra = active * max(0, minutes - tier.minutes) * row.topup_net_usd_per_minute
        gross += row.price_usd * row.sold
        refunds += row.price_usd * returned
        upfront += before
        credits += extra
        monthly += service
        details.append({
            "version": row.version, "sold": row.sold, "expected_refunds": _usd(returned),
            "monthly_minutes_each": minutes, "included_minutes_each": tier.minutes,
            "seller_payout_usd": _usd(proceeds), "upfront_usd": _usd(before),
            "monthly_service_usd": _usd(service), "monthly_topup_receipts_usd": _usd(extra),
            "horizon_contribution_before_fixed_usd": _usd(proceeds - before - (service - extra) * data.horizon_months),
        })
    payout = (gross - refunds) * data.seller_fraction
    remaining = payout - upfront
    burn = monthly - credits
    end = remaining - burn * data.horizon_months
    cash = end - (payout if months > data.horizon_months else ZERO)
    return {
        "tiers": details, "gross_usd": _usd(gross), "gross_refunds_usd": _usd(refunds),
        "seller_payout_usd": _usd(payout), "upfront_usd": _usd(upfront),
        "monthly_cost_usd": _usd(monthly), "monthly_topup_receipts_usd": _usd(credits),
        "monthly_net_burn_usd": _usd(burn),
        "cash_required_through_payout_ignoring_topups_usd": _usd(upfront + monthly * months),
        "horizon_cost_usd": _usd(upfront + monthly * data.horizon_months),
        "horizon_balance_including_pending_payout_usd": _usd(end),
        "horizon_cash_after_settled_payouts_usd": _usd(cash),
        "whole_months_funded_from_proceeds": int(max(ZERO, remaining) // burn) if burn > 0 else None,
    }


def project(catalog_bytes: bytes, assumption_bytes: bytes) -> dict:
    product, catalog = catalog_from(catalog_bytes)
    try:
        doc = json_object(assumption_bytes)
        if not isinstance(doc.get("sale_at"), str) or "T" not in doc["sale_at"]:
            raise ValueError
        doc["sale_at"] = datetime.fromisoformat(doc["sale_at"])
        data = _Cohort.model_validate(doc)
        if data.product_id != product or data.catalog_sha256 != hashlib.sha256(catalog_bytes).hexdigest():
            raise DealError("wrong_offer_or_digest")
        with localcontext() as ctx:
            ctx.prec = 80
            terms = _resolve(data, catalog)
            start = data.sale_at.astimezone(UTC).date()
            payout = start + timedelta(days=data.payout_delay_days)
            end = _month(start, data.horizon_months)
            months = 1
            while _month(start, months) <= payout:
                months += 1
            rates = data.cost_per_minute_usd
            rate = sum((getattr(rates, item) for item in _UnitCosts.model_fields), ZERO)
            if not rate:
                raise DealError("missing_minute_cost")
            return {
                "currency": "USD", "scope": "projection_only", "catalog_sha256": data.catalog_sha256,
                "assumptions_sha256": hashlib.sha256(assumption_bytes).hexdigest(),
                "horizon_months": data.horizon_months, "horizon_end_exclusive": end.isoformat(),
                "payout_date": payout.isoformat(), "service_months_through_payout": months,
                "cost_per_minute_usd": _usd(rate), "fixed_monthly_usd": _usd(data.fixed_monthly_usd),
                "scenarios": {mode: _scenario(data, terms, mode, rate, months)
                              for mode in ("representative", "high", "all_included_no_topups")},
            }
    except DealError:
        raise
    except (TypeError, ValueError, OverflowError, RecursionError, ArithmeticError):
        raise DealError("invalid_assumptions") from None
