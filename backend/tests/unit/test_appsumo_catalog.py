"""Versioned deal terms do not grant access merely because a tier number matches."""
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from app.domain.services.appsumo.catalog import DealCatalog, DealTier, UnmappedPlan

START = datetime(2026, 1, 1, tzinfo=UTC)


def terms(**overrides):
    return dict(dict(
        version="sample-1", partner_plan_name="Example", tier=1, effective_from=START,
        minutes=60, agents=2, users=3, campaigns=4, concurrent_calls=2, allow_topups=True,
    ), **overrides)


@pytest.mark.parametrize("change", [
    {"minutes": 0}, {"minutes": -1}, {"agents": True}, {"users": "3"}, {"campaigns": 0},
    {"tier": 0}, {"concurrent_calls": 0}, {"allow_topups": "true"}, {"version": ""},
    {"partner_plan_name": " "}, {"effective_from": START.replace(tzinfo=None)},
    {"price": 0}, {"version": "../term"}, {"minutes": 2**31}, {"partner_plan_name": "a\nb"},
])
def test_invalid_or_ambiguous_entitlement_is_rejected(change):
    with pytest.raises(ValidationError):
        DealTier(**terms(**change))


def test_named_plan_and_original_purchase_date_pin_the_version():
    first = DealTier(**terms())
    second = DealTier(**terms(version="sample-2", minutes=120, effective_from=START + timedelta(days=5)))
    renamed = DealTier(**terms(version="different", partner_plan_name="Different", minutes=75))
    catalog = DealCatalog([renamed, second, first])
    assert catalog.resolve("Example", 1, START).minutes == 60
    assert catalog.resolve("Example", 1, START + timedelta(days=5)).minutes == 120
    assert catalog.resolve("Different", 1, START).minutes == 75
    for name, number, when in [
        ("Example", 2, START), ("Example", 1, START - timedelta(seconds=1)),
        ("example", 1, START), (None, 1, START), ("Example", True, START),
        ("Example", 1, START.replace(tzinfo=None)),
    ]:
        with pytest.raises(UnmappedPlan):
            catalog.resolve(name, number, when)
    with pytest.raises(ValidationError):
        first.minutes = 20


def test_duplicate_version_or_competing_effective_rows_are_invalid():
    first = DealTier(**terms())
    for change in ({"version": "collision"}, {"partner_plan_name": "Different"}, {"tier": 2}):
        with pytest.raises(ValueError):
            DealCatalog([first, DealTier(**terms(**change))])


def test_json_load_is_explicit_and_empty_catalog_gives_nothing():
    with pytest.raises(UnmappedPlan):
        DealCatalog([]).resolve("Example", 1, START)
    first = DealTier(**terms())
    assert DealTier.model_validate_json(first.model_dump_json()) == first
