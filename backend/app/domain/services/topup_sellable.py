"""The one rule for "can this minute bundle be sold?".

Used by the public lists (``/plans/subscriber-bundles``, ``/plans/payg``), the
signed-in list (``GET /billing/topups/packages``) and checkout
(``TopupService._package``), so what is shown is exactly what can be bought.
"""

from __future__ import annotations

from typing import Mapping, Optional

from app.domain.services.billing_catalog import _EXPONENTS


def unsellable_reason(row: Mapping) -> Optional[str]:
    """None when the bundle can be sold, else a short code naming why not."""
    if row.get("expires_days") is not None:
        # Bought minutes carry over until used; the meter has no expiry.
        return "expires"
    if str(row.get("currency") or "").lower() not in _EXPONENTS:
        # The credit path fails closed on a currency outside this table.
        return "unsupported_currency"
    if (row.get("minutes") or 0) <= 0:
        return "no_minutes"
    if (row.get("price_cents") or 0) <= 0:
        return "not_priced"
    return None


def sellable(row: Mapping) -> bool:
    return unsellable_reason(row) is None
