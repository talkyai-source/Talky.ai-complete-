"""Business hours must still block when tenant limits come from the cache.

Bug hunt 2026-10-10 (outbound-telephony-dialer-5): _get_tenant_limits cached
respect_business_hours but not business_hours_start/end. On a cache hit the
times came back None, _check_business_hours skipped its window test and
passed. Only the first call of each 60 s window was held to business hours;
every later call in a dialing campaign went out at any hour.
"""
from __future__ import annotations

import json
from datetime import datetime, time
from unittest.mock import patch

import pytz

from app.domain.services.call_guard import CallGuard
from tests.unit.test_call_guard_spend_limit_decimal import _FakeConn, _FakePool, _row

TENANT = "00000000-0000-0000-0000-000000000001"


class _DictRedis:
    def __init__(self):
        self.store, self.hits = {}, 0

    async def get(self, key):
        value = self.store.get(key)
        if value is not None:
            self.hits += 1
        return value

    async def setex(self, key, ttl, value):
        self.store[key] = value


class _EightPmUtc:
    @staticmethod
    def now(tz=None):
        frozen = datetime(2026, 1, 15, 20, 0, tzinfo=pytz.UTC)
        return frozen.astimezone(tz) if tz else frozen


def _guard(redis):
    row = _row(respect_business_hours=True, business_hours_start=time(9, 0),
               business_hours_end=time(17, 0), business_hours_timezone="UTC")
    return CallGuard(db_pool=_FakePool(_FakeConn(row)), redis_client=redis)


async def test_a_cached_evaluation_still_blocks_outside_business_hours():
    redis = _DictRedis()
    guard = _guard(redis)
    from_db = await guard._get_tenant_limits(TENANT)
    from_cache = await guard._get_tenant_limits(TENANT)
    assert redis.hits == 1
    assert (from_cache.business_hours_start, from_cache.business_hours_end) == (time(9, 0), time(17, 0))

    with patch("app.domain.services.call_guard.datetime", _EightPmUtc):
        for limits in (from_db, from_cache):
            result = await guard._check_business_hours(
                tenant_id=TENANT, phone_number="unparseable", tenant_limits=limits)
            assert result.passed is False and result.reason == "outside_business_hours"


async def test_an_entry_cached_without_the_hours_is_reloaded_not_trusted():
    # Entries written before the hours were cached live for up to 60 s after deploy.
    redis = _DictRedis()
    redis.store[f"callguard:limits:tenant:{TENANT}"] = json.dumps(
        {"respect_business_hours": True, "business_hours_timezone": "UTC"})
    limits = await _guard(redis)._get_tenant_limits(TENANT)
    assert (limits.business_hours_start, limits.business_hours_end) == (time(9, 0), time(17, 0))


async def test_an_enabled_incomplete_schedule_never_becomes_all_day_permission():
    from app.domain.services.call_guard import TenantCallLimits

    guard = CallGuard(db_pool=object())
    for start, end in ((None, None), (time(9), None), (None, time(17))):
        limits = TenantCallLimits(
            respect_business_hours=True, business_hours_start=start, business_hours_end=end,
        )
        result = await guard._check_business_hours(TENANT, "+12025550106", limits)
        assert result.passed is False
        assert result.reason.startswith("check_error_blocked")


async def test_overnight_window_and_midnight_use_the_recipient_clock():
    from app.domain.services.call_guard import TenantCallLimits

    guard = CallGuard(db_pool=object())
    # At 20:00 UTC in January, the east coast is at 15:00 and the west coast at 12:00.
    limits = TenantCallLimits(
        respect_business_hours=True, business_hours_start=time(14), business_hours_end=time(0),
    )
    with patch("app.domain.services.call_guard.datetime", _EightPmUtc):
        east = await guard._check_business_hours(TENANT, "+12025550106", limits)
        west = await guard._check_business_hours(TENANT, "+13235550106", limits)
    assert east.passed and east.details["timezone"] == "America/New_York"
    assert not west.passed and west.reason == "outside_business_hours"
    assert west.details["timezone"] == "America/Los_Angeles"


def test_enabled_call_window_requires_a_complete_pair_of_local_times_and_a_known_zone():
    import pytest
    from pydantic import ValidationError

    from app.api.v1.endpoints.call_limits import TenantCallLimitsSchema

    for start, end, zone in (
        (None, "17:00", "UTC"), ("09:00", None, "UTC"), (None, None, "UTC"),
        ("24:00", "16:00", "UTC"), ("09:60", "16:00", "UTC"),
        ("09:00+03:00", "17:00", "UTC"), ("9", "17:00", "UTC"),
        ("09:00", "17:00", "Example/Unknown"),
    ):
        with pytest.raises(ValidationError):
            TenantCallLimitsSchema(
                respect_business_hours=True, business_hours_timezone=zone,
                business_hours_start=start, business_hours_end=end,
            )
    assert not TenantCallLimitsSchema().respect_business_hours
    for start, end in (("09:00:00", "17:00:00"), ("19:00", "00:00")):
        assert TenantCallLimitsSchema(
            respect_business_hours=True, business_hours_start=start, business_hours_end=end,
        ).respect_business_hours


async def test_a_recent_cache_entry_cannot_restore_a_replaced_or_tightened_policy():
    from uuid import uuid4

    redis = _DictRedis()
    first = _row(id=uuid4(), updated_at=datetime(2026, 1, 1, tzinfo=pytz.UTC))
    conn = _FakeConn(first)
    guard = CallGuard(db_pool=_FakePool(conn), redis_client=redis)
    allowed = await guard._get_tenant_limits(TENANT)
    assert allowed.respect_business_hours is False
    assert (await guard._get_tenant_limits(TENANT)).respect_business_hours is False
    assert redis.hits == 1

    # The operator replaces the active row within the lifetime of a warm cache.
    conn._row = _row(
        id=uuid4(), updated_at=first["updated_at"], respect_business_hours=True,
        business_hours_start=time(9), business_hours_end=time(17),
    )
    replacement = await guard._get_tenant_limits(TENANT)
    assert replacement.respect_business_hours and replacement.business_hours_end == time(17)

    # Updating in place can change a limit without assigning a different row ID.
    conn._row.update(updated_at=datetime(2026, 1, 2, tzinfo=pytz.UTC), blocked_country_codes=["CA"])
    changed = await guard._get_tenant_limits(TENANT)
    assert changed.blocked_country_codes == ["CA"]
    conn._row = None
    assert (await guard._get_tenant_limits(TENANT)).blocked_country_codes == []


def test_destination_settings_validate_regions_and_preserve_full_phone_prefixes():
    import pytest
    from pydantic import ValidationError

    from app.api.v1.endpoints.call_limits import TenantCallLimitsSchema

    limits = TenantCallLimitsSchema(
        blocked_country_codes=[" ca "], allowed_country_codes=["us", "gb"], blocked_prefixes=["+1900"],
    )
    assert limits.blocked_country_codes == ["CA"]
    assert limits.allowed_country_codes == ["US", "GB"]
    assert limits.blocked_prefixes == ["+1900"]
    for invalid in (
        {"blocked_country_codes": ["ZZ"]},
        {"allowed_country_codes": [""]},
        {"blocked_prefixes": [""]},
        {"blocked_prefixes": ["+1-900"]},
        {"blocked_prefixes": ["+0123"]},
    ):
        with pytest.raises(ValidationError):
            TenantCallLimitsSchema(**invalid)


async def test_truncated_cached_settings_cannot_erase_a_country_restriction():
    from uuid import uuid4

    redis = _DictRedis()
    row = _row(id=uuid4(), updated_at=datetime(2026, 1, 1, tzinfo=pytz.UTC), blocked_country_codes=["CA"])
    guard = CallGuard(db_pool=_FakePool(_FakeConn(row)), redis_client=redis)
    assert (await guard._get_tenant_limits(TENANT)).blocked_country_codes == ["CA"]
    name = f"callguard:limits:tenant:{TENANT}"
    cached = json.loads(redis.store[name])
    del cached["blocked_country_codes"]
    redis.store[name] = json.dumps(cached)
    result = await guard.check_transfer_destination(TENANT, "+14165550106")
    assert not result.passed and result.reason == "blocked_country: CA"

async def test_an_unknown_callee_and_invalid_fallback_cannot_silently_use_utc():
    from app.domain.services.call_guard import TenantCallLimits

    guard = CallGuard(db_pool=object())
    with patch("app.domain.services.call_guard.datetime", _EightPmUtc):
        for zone in ("Example/Unknown", ""):
            limits = TenantCallLimits(
                respect_business_hours=True,
                business_hours_start=time(19),
                business_hours_end=time(21),
                business_hours_timezone=zone,
            )
            result = await guard._check_business_hours(TENANT, "unresolved", limits)
            assert not result.passed and result.reason.startswith("check_error_blocked")
