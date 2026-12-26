"""Resolve the deal a buyer purchased, even when a tier number is reused."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Iterable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, field_validator

PositiveCount = Annotated[int, Field(gt=0, le=2_147_483_647)]


class UnmappedPlan(ValueError):
    """The purchase cannot be mapped to exactly one approved version."""


class DealTier(BaseModel):
    """One monthly allowance, reset on the activation anniversary, with finite limits."""

    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)

    version: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,31}$")
    partner_plan_name: str = Field(min_length=1, max_length=150)
    tier: PositiveCount
    effective_from: AwareDatetime
    minutes: PositiveCount
    agents: PositiveCount
    users: PositiveCount
    campaigns: PositiveCount
    concurrent_calls: PositiveCount
    allow_topups: bool

    @field_validator("partner_plan_name")
    @classmethod
    def validate_plan_name(cls, value: str) -> str:
        if value.strip() != value or not value.isprintable():
            raise ValueError("Use the exact printable partner plan name without surrounding spaces")
        return value


class DealCatalog:
    def __init__(self, versions: Iterable[DealTier]):
        self.versions = tuple(versions)
        if (len({v.version for v in self.versions}) != len(self.versions)
                or len({(v.partner_plan_name, v.tier, v.effective_from) for v in self.versions})
                != len(self.versions)):
            raise ValueError("Conflicting deal versions")

    def resolve(self, name: str | None, tier: int, purchased_at: datetime) -> DealTier:
        if type(tier) is not int or purchased_at.utcoffset() is None:
            raise UnmappedPlan("Invalid purchase coordinates")
        eligible = [v for v in self.versions if v.partner_plan_name == name
                    and v.tier == tier and v.effective_from <= purchased_at]
        if not eligible:
            raise UnmappedPlan("No approved terms for this purchase")
        return max(eligible, key=lambda v: v.effective_from)
