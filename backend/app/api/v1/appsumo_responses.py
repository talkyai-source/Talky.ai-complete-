"""Fields permitted in partner acknowledgements, buyer views and private staff reviews."""
from __future__ import annotations

from typing import Annotated, Literal
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, Field, NonNegativeInt, PositiveInt


class AppSumoSignedOut(BaseModel):
    success: Literal[True]


class AppSumoReceipt(BaseModel):
    success: Literal[True]
    event: Literal["purchase", "activate", "deactivate", "upgrade", "downgrade", "migrate", "renewed", "past_due"]


class AppSumoCodeReview(BaseModel):
    result: Literal["review"]


class AppSumoClaimResult(BaseModel):
    result: Literal["bound", "unchanged"]


class AppSumoResumeResult(BaseModel):
    result: Literal["resumed", "unchanged"]


class AppSumoDisabled(BaseModel):
    enabled: Literal[False]


class AppSumoTerms(BaseModel):
    partner_plan_name: str
    tier: PositiveInt
    minutes: PositiveInt
    users: PositiveInt
    agents: PositiveInt
    campaigns: PositiveInt
    concurrent_calls: PositiveInt
    allow_topups: bool


class AppSumoOffer(BaseModel):
    """Public. Approved terms only, and none while new activations are closed."""

    open: bool
    code_redemption: bool
    tiers: list[AppSumoTerms]


class AppSumoTier(AppSumoTerms):
    version: str


class AppSumoGrant(AppSumoTier):
    bound_at: AwareDatetime


class AppSumoPreview(AppSumoTier):
    expires_at: AwareDatetime


class AppSumoMinutes(BaseModel):
    used_minutes: NonNegativeInt
    included_minutes_left: NonNegativeInt
    purchased_minutes_left: NonNegativeInt
    remaining_minutes: NonNegativeInt


class AppSumoCounts(BaseModel):
    """What the workspace uses now, counted as the plan limits count it."""

    users: NonNegativeInt
    agents: NonNegativeInt
    campaigns: NonNegativeInt
    calls: NonNegativeInt
    # Open team invitations; each holds a seat. None when they could not be read.
    invitations: NonNegativeInt | None = None


class AppSumoAccount(BaseModel):
    enabled: Literal[True]
    tenant_id: UUID
    workspace: str
    status: Literal["active", "paused", "none"]
    current: AppSumoGrant | None
    usage: AppSumoMinutes | None
    window_start: AwareDatetime | None
    renews_at: AwareDatetime | None


class AppSumoBuyer(AppSumoAccount):
    counts: AppSumoCounts | None
    code_redemption: bool
    intake_open: bool
    prepaid_resumed: bool
    owner: bool
    recent_sign_in: bool
    pending: AppSumoPreview | None
    pending_problem: Literal["invalid_ticket", "already_bound"] | None


class AppSumoLicenseRecord(BaseModel):
    state: Literal["active", "deactivated"]
    purchased_at: AwareDatetime
    bound_at: AwareDatetime
    paid_resumed_at: AwareDatetime | None
    version: str
    tier: PositiveInt
    partner_plan_name: str


class AppSumoEventRecord(BaseModel):
    event_kind: Literal["purchase", "activate", "upgrade", "downgrade", "deactivate", "migrate", "bind", "resume"]
    version: str
    refund: bool
    result: Literal["applied", "stale", "unchanged"]
    actor_id: UUID | None
    occurred_at: AwareDatetime
    recorded_at: AwareDatetime


class AppSumoMovement(BaseModel):
    kind: str
    entries: PositiveInt
    minutes: int


class AppSumoAssignedCosts(BaseModel):
    lines: PositiveInt
    statements: PositiveInt
    calls: NonNegativeInt
    subtotal_usd: str


class AppSumoCosts(BaseModel):
    """The two subtotals may overlap. Report each independently."""

    starts_at: AwareDatetime
    ends_at: AwareDatetime
    observed_events: NonNegativeInt
    priced_events: NonNegativeInt
    linked_calls: NonNegativeInt
    known_subtotal_usd: str | None
    coverage: Literal["partial", "unavailable"]
    assigned: AppSumoAssignedCosts | None


class AppSumoReview(AppSumoAccount):
    license: AppSumoLicenseRecord | None
    movements: list[AppSumoMovement]
    history: list[AppSumoEventRecord]
    next_offset: Annotated[int, Field(ge=0, le=10_000)] | None
    costs: AppSumoCosts | None


class AppSumoMatch(BaseModel):
    state: Literal["inactive", "active", "deactivated"]
    replaced: bool
    refunded: bool
    tier: PositiveInt
    partner_plan_name: str
    purchased_at: AwareDatetime
    tenant_id: UUID | None
    workspace: str | None


class AppSumoSearch(BaseModel):
    enabled: Literal[True]
    match: AppSumoMatch | None


BuyerResponse = Annotated[AppSumoDisabled | AppSumoBuyer, Field(discriminator="enabled")]
ReviewResponse = Annotated[AppSumoDisabled | AppSumoReview, Field(discriminator="enabled")]
LookupResponse = Annotated[AppSumoDisabled | AppSumoSearch, Field(discriminator="enabled")]
