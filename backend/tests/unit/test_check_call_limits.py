"""The release check lists exactly the saved limits that would stop a workspace's calls."""
from datetime import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.domain.services.call_guard import CallGuard, TenantCallLimits
from scripts.check_call_limits import problems

GOOD = {"allowed_country_codes": ["US", "gb"], "blocked_country_codes": [], "blocked_prefixes": ["+1900"],
        "respect_business_hours": True, "business_hours_start": time(9), "business_hours_end": time(17),
        "business_hours_timezone": "UTC"}
CASES = [({}, []), ({"blocked_prefixes": None}, []),
         ({"blocked_prefixes": ["+1900", "1900"]}, ["blocked_prefixes"]),
         ({"allowed_country_codes": ["UK"]}, ["allowed_country_codes"]),
         ({"blocked_country_codes": ["United States"]}, ["blocked_country_codes"]),
         ({"business_hours_end": None}, ["business_hours_end"]),
         ({"business_hours_timezone": "Mars/Olympus"}, ["business_hours_timezone"]),
         ({"respect_business_hours": False, "business_hours_start": None, "business_hours_timezone": "none"}, [])]


@pytest.mark.parametrize("change,expected", CASES)
def test_lists_only_settings_that_cannot_be_applied(change, expected):
    assert problems({**GOOD, **change}) == expected


@pytest.mark.asyncio
@pytest.mark.parametrize("change,expected", [case for case in CASES if case[0].get("blocked_prefixes", True) is not None])
async def test_the_list_agrees_with_the_call_guard(monkeypatch, change, expected):
    monkeypatch.setattr("app.domain.services.phone_timezone.resolve_timezone",
                        AsyncMock(side_effect=lambda *_, tenant_fallback_tz=None, **__: tenant_fallback_tz))
    guard = CallGuard.__new__(CallGuard)
    guard._redis = None
    limits = TenantCallLimits(**{**GOOD, **change})
    answers = [await guard._check_geographic("+12025550147", limits),
               await guard._check_business_hours("tenant", "+12025550147", limits)]
    refused = [a for a in answers if not a.passed and a.reason.startswith("check_error_blocked")]
    assert bool(refused) is bool(expected), SimpleNamespace(answers=answers)
