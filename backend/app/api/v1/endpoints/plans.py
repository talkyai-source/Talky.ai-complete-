"""Public plan capabilities and verified server-owned purchase options."""

import json
import logging

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from app.api.v1.dependencies import get_db_pool
from app.core.db_utils import acquire_with_tenant
from app.domain.services import billing_mode
from app.domain.services.billing_catalog import _EXPONENTS, list_plan_catalog
from app.domain.services.payg import PAYG, PAYG_PLAN_ID, SUBSCRIBER
from app.domain.services.topup_service import TopupService

router = APIRouter(prefix="/plans", tags=["plans"])
logger = logging.getLogger(__name__)


class PublicMinuteBundle(BaseModel):
    code: str
    minutes: int
    price_cents: int
    currency: str
    currency_exponent: int


def _public_bundles(packages):
    """Publish paid, non-expiring bundles that checkout can credit."""
    for row in packages:
        exponent = _EXPONENTS.get(row["currency"].lower())
        if row["expires_days"] is not None or exponent is None or row["minutes"] <= 0 or row["price_cents"] <= 0:
            continue
        yield row["name"], PublicMinuteBundle(**row, currency_exponent=exponent)


def public_bundles_available() -> bool:
    available, _ = billing_mode.topup_availability(
        is_platform_admin=False, email=None, live_topups_enabled=billing_mode.live_topups_enabled()
    )
    return available and billing_mode.get_billing_mode() == "live"


@router.get("/subscriber-bundles", response_model=list[PublicMinuteBundle])
async def subscriber_bundles(pool=Depends(get_db_pool)):
    """Current public prices for paid-plan top-ups. Checkout verifies the account separately."""
    if not public_bundles_available():
        return []
    try:
        packages = await TopupService(pool).packages(SUBSCRIBER)
        return [bundle for _, bundle in _public_bundles(packages)]
    except Exception as exc:
        logger.exception("Unable to load subscriber bundle prices")
        raise HTTPException(status_code=503, detail="Subscriber bundle prices could not be verified.") from exc


@router.get("/")
async def list_plans(pool=Depends(get_db_pool)):
    try:
        return await list_plan_catalog(pool)
    except Exception as exc:
        logger.exception("Unable to load billing catalog")
        raise HTTPException(
            status_code=503, detail="Pricing is temporarily unavailable. Please try again."
        ) from exc


@router.get("/payg")
async def pay_as_you_go(pool=Depends(get_db_pool)):
    """The prepaid plan and its current minute bundles, for the public pricing page.

    Prices live in ``topup_packages`` (audience ``payg``) and change through the
    Admin API without a release, so the page reads them from here.
    """
    try:
        async with acquire_with_tenant(pool, None) as conn:
            plan = await conn.fetchrow(
                "SELECT id, name, description, agents, concurrent_calls, features FROM plans "
                "WHERE id = $1 AND billing_model = 'prepaid'",
                PAYG_PLAN_ID,
            )
            packages = await conn.fetch(
                """SELECT code, name, minutes, price_cents, currency, expires_days FROM topup_packages
                   WHERE is_active AND audience = $1 ORDER BY sort_order, minutes""",
                PAYG,
            )
    except Exception as exc:
        logger.exception("Unable to load pay-as-you-go prices")
        raise HTTPException(
            status_code=503, detail="Pricing is temporarily unavailable. Please try again."
        ) from exc
    offered = [
        {**bundle.model_dump(), "name": name,
         "price_per_minute_cents": round(bundle.price_cents / bundle.minutes, 2)}
        for name, bundle in _public_bundles(packages)
    ]
    if plan is None or not offered:
        raise HTTPException(status_code=404, detail="Pay as you go is not offered.")
    features = plan["features"]
    if isinstance(features, str):
        features = json.loads(features)
    return {
        "checkout_available": public_bundles_available(),
        "plan": {**dict(plan), "features": list(features or [])},
        "packages": offered,
    }
