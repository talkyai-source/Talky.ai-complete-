"""
Call Guard Service (Day 7)

Unified pre-call validation service.

Ensures ALL security and business rules are checked before call initiation:
- Tenant/partner status
- Rate limits
- Concurrency
- Feature flags
- Geographic restrictions
- Abuse patterns

References:
- CTIA Anti-Fraud Best Practices
- OWASP Voice Security
- Twilio Security Guidelines
- FCA Telecom Fraud Guidance (UK)

Usage:
    guard = CallGuard(redis_client, db_pool)
    result = await guard.evaluate(
        tenant_id="...",
        phone_number="+1234567890",
        campaign_id="...",
        user_id="..."
    )

    if result.decision == GuardDecision.ALLOW:
        await initiate_call(...)
    else:
        handle_blocked_call(result)
"""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, time
from enum import Enum
from typing import Any, Dict, List, Optional, Tuple
from uuid import UUID, uuid4

import asyncpg

from app.core.db_utils import acquire_with_tenant
from app.domain.services.abuse_rules import check_abuse_rules
from app.domain.services.call_volume_limits import check_volume_limits
from app.domain.services.telephony_rate_limiter import TelephonyRateLimiter, RateLimitAction
from app.domain.services.telephony_concurrency_limiter import TelephonyConcurrencyLimiter, LeaseKind
from app.domain.services.phone_number_normalizer import (
    normalize_suppression_key,
    region_of_e164,
    validate_country,
    validate_dial_prefix,
)
from app.domain.services.platform_runtime_controls import get_outbound_call_pause
from app.domain.services.telephony.call_authority import read_call_authority
from app.domain.services.subscription_status import (
    SUBSCRIPTION_BLOCKED_STATUSES,
    TENANT_BLOCKED_STATUSES,
    canonical as canonical_subscription_status,
    is_blocked as subscription_status_is_blocked,
)

logger = logging.getLogger(__name__)

# E.164 validation regex
_E164_RE = re.compile(r"^\+[1-9]\d{1,14}$")


class GuardDecision(str, Enum):
    """Possible decisions from the call guard."""

    ALLOW = "allow"
    BLOCK = "block"
    QUEUE = "queue"
    THROTTLE = "throttle"


class GuardCheck(str, Enum):
    """Individual guard checks performed."""

    PLATFORM_CALLS_ENABLED = "platform_calls_enabled"
    TENANT_ACTIVE = "tenant_active"
    PARTNER_ACTIVE = "partner_active"
    SUBSCRIPTION_VALID = "subscription_valid"
    FEATURE_ENABLED = "feature_enabled"
    RATE_LIMIT = "rate_limit"
    CONCURRENCY_LIMIT = "concurrency_limit"
    GEOGRAPHIC_ALLOWED = "geographic_allowed"
    NUMBER_VALID = "number_valid"
    BUSINESS_HOURS = "business_hours"
    DNC_CHECK = "dnc_check"
    VELOCITY_CHECK = "velocity_check"
    SPEND_LIMIT = "spend_limit"
    MINUTES_QUOTA = "minutes_quota"


# Checks that must FAIL CLOSED (block) when the check function itself raises,
# rather than the generic "infra error -> treat as passed" fallback used for
# ordinary availability checks (rate limiter, concurrency, etc.). These are
# compliance-critical: silently allowing a call to proceed because a DNC (or
# spend-cap) lookup errored is a compliance violation, not a mere degraded
# experience. Calling hours, blocked destinations and abuse velocity are the
# same kind of rule (QA F7-07): a failed lookup must not dial at night or into
# a blocked country. The dialer defers a ``check_error_blocked`` job and
# retries. Keep this set narrow — everything NOT listed here keeps the
# original fail-open-on-infra-error behavior intentionally, so a DB blip in
# e.g. the rate limiter or concurrency lookup never blocks legitimate calls.
_FAIL_CLOSED_ON_ERROR_CHECKS = frozenset(
    {
        GuardCheck.PLATFORM_CALLS_ENABLED,
        GuardCheck.TENANT_ACTIVE,
        GuardCheck.DNC_CHECK,
        GuardCheck.SPEND_LIMIT,
        GuardCheck.MINUTES_QUOTA,
        GuardCheck.GEOGRAPHIC_ALLOWED,
        GuardCheck.BUSINESS_HOURS,
        GuardCheck.VELOCITY_CHECK,
    }
)


_ESTIMATED_COST_PER_MINUTE = 0.05


@dataclass
class CheckResult:
    """Result of a single guard check."""

    check: GuardCheck
    passed: bool
    latency_ms: int = 0
    reason: Optional[str] = None
    details: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "check": self.check.value,
            "passed": self.passed,
            "latency_ms": self.latency_ms,
            "reason": self.reason,
            "details": self.details,
        }


# Reason prefix of a check that could not be answered because of an
# infrastructure error. It is the vocabulary ``dialer_worker`` recognises
# (``_GUARD_INFRA_REASON_PREFIXES``) as a TRANSIENT denial: the job is deferred
# ~60 s and retried, never terminally blocked and never dialled.
_CHECK_ERROR_BLOCKED = "check_error_blocked"
# Reason of an account gate that passed only because its schema is not there.
_SCHEMA_CHECK_SKIPPED = "schema_check_skipped"


def _is_premium_rate(e164: str) -> bool:
    """True for a premium-rate line (phonenumbers metadata).

    phonenumbers puts UK 084x/087x "service numbers" in that class too, but
    their service charge is capped and they are common business lines, so they
    stay callable; the 09x-style ranges (UK 09, US 900, AU 1900) are refused.
    """
    import phonenumbers

    try:
        parsed = phonenumbers.parse(e164, None)
    except phonenumbers.NumberParseException:
        return False
    if phonenumbers.number_type(parsed) != phonenumbers.PhoneNumberType.PREMIUM_RATE:
        return False
    national = phonenumbers.national_significant_number(parsed)
    return not (parsed.country_code == 44 and national.startswith(("84", "87")))


def _is_missing_schema_error(exc: BaseException) -> bool:
    """True only when ``exc`` means "that table / column does not exist".

    This is the single case in which an account gate or the limits loader may
    stand down (the deployment predates the column). Every other database
    error -- a dropped connection, a timeout, a server in recovery -- says
    nothing about the tenant's state, so it must not be read as "fine".
    """
    return isinstance(exc, (asyncpg.UndefinedTableError, asyncpg.UndefinedColumnError))


def _check_unavailable(check: GuardCheck, exc: BaseException) -> CheckResult:
    """Fail-closed result for a check whose lookup errored (transient)."""
    logger.warning(
        "guard check %s could not be answered -- failing CLOSED (call deferred): %s: %s",
        check.value, type(exc).__name__, exc,
    )
    return CheckResult(
        check=check,
        passed=False,
        reason=f"{_CHECK_ERROR_BLOCKED}: {type(exc).__name__}",
        details={"error": str(exc)},
    )


@dataclass
class GuardResult:
    """Complete result from call guard evaluation."""

    decision: GuardDecision
    tenant_id: str
    phone_number: str
    check_results: List[CheckResult]
    failed_checks: List[GuardCheck]
    total_latency_ms: int
    queue_position: Optional[int] = None
    retry_after_seconds: Optional[int] = None
    call_id: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "decision": self.decision.value,
            "tenant_id": self.tenant_id,
            "phone_number": self.phone_number,
            "call_id": self.call_id,
            "checks": [r.to_dict() for r in self.check_results],
            "failed_checks": [c.value for c in self.failed_checks],
            "total_latency_ms": self.total_latency_ms,
            "queue_position": self.queue_position,
            "retry_after_seconds": self.retry_after_seconds,
        }


@dataclass
class TenantCallLimits:
    """Tenant call limits configuration."""

    calls_per_minute: int = 60
    calls_per_hour: int = 1000
    calls_per_day: int = 10000
    max_concurrent_calls: int = 10
    max_queue_size: int = 50
    monthly_minutes_allocated: int = 0
    monthly_minutes_used: int = 0
    monthly_spend_cap: Optional[float] = None
    monthly_spend_used: float = 0.0
    max_call_duration_seconds: int = 3600
    min_call_interval_seconds: int = 300
    allowed_country_codes: List[str] = field(default_factory=list)
    blocked_country_codes: List[str] = field(default_factory=list)
    blocked_prefixes: List[str] = field(default_factory=list)
    features_enabled: Dict[str, Any] = field(default_factory=dict)
    features_disabled: Dict[str, Any] = field(default_factory=dict)
    respect_business_hours: bool = False
    business_hours_start: Optional[time] = None
    business_hours_end: Optional[time] = None
    business_hours_timezone: str = "UTC"
    is_active: bool = True


@dataclass
class PartnerLimits:
    """Partner aggregate limits."""

    max_tenants: int = 10
    current_tenant_count: int = 0
    aggregate_calls_per_minute: int = 600
    aggregate_calls_per_hour: int = 10000
    aggregate_calls_per_day: int = 100000
    aggregate_concurrent_calls: int = 100
    revenue_share_percent: float = 20.0
    min_billing_amount: float = 100.0
    max_billing_amount: Optional[float] = None
    feature_whitelist: List[str] = field(default_factory=list)
    feature_blacklist: List[str] = field(default_factory=list)
    fraud_detection_sensitivity: int = 50
    is_active: bool = True


class CallGuard:
    """
    Centralized call authorization service.

    All call initiation MUST pass through CallGuard.evaluate() before
    being handed to telephony adapters.

    Performance targets:
    - Total latency: < 100ms p99
    - Database queries: Minimized with caching
    - Fail-closed: Any errors result in BLOCK
    """

    def __init__(
        self,
        db_pool: asyncpg.Pool,
        redis_client: Optional[Any] = None,
        rate_limiter: Optional[TelephonyRateLimiter] = None,
        concurrency_limiter: Optional[TelephonyConcurrencyLimiter] = None,
        fail_open: bool = False,
    ):
        """
        Initialize Call Guard.

        Args:
            db_pool: PostgreSQL connection pool
            redis_client: Redis client for caching
            rate_limiter: Existing TelephonyRateLimiter instance
            concurrency_limiter: Existing TelephonyConcurrencyLimiter instance
            fail_open: If True, allow calls when guard fails (not recommended)
        """
        self._db_pool = db_pool
        self._redis = redis_client
        self._rate_limiter = rate_limiter or TelephonyRateLimiter(redis_client)
        self._concurrency_limiter = concurrency_limiter or TelephonyConcurrencyLimiter(redis_client)
        self._fail_open = fail_open

    async def evaluate(
        self,
        tenant_id: str,
        phone_number: str,
        campaign_id: Optional[str] = None,
        user_id: Optional[str] = None,
        call_type: str = "outbound",
        estimated_duration_seconds: Optional[int] = None,
        feature_required: Optional[str] = None,
        lead_id: Optional[str] = None,
        call_id: Optional[str] = None,
    ) -> GuardResult:
        """
        Evaluate if a call should be allowed.

        Runs all guard checks in order of priority. First failure determines
        the outcome (fail-fast).

        Args:
            tenant_id: UUID of the tenant initiating the call
            phone_number: E.164 formatted phone number
            campaign_id: Optional campaign context
            user_id: Optional user initiating the call
            call_type: outbound, inbound, or transfer
            estimated_duration_seconds: Estimated call duration for spend checks
            feature_required: Feature flag to check (e.g., "international_calls")
            lead_id: Optional lead being dialled. Supplied by the dialer so
                the DNC check can also honour the per-lead
                ``leads.do_not_call`` suppression flag; omit it and only the
                tenant DNC list is consulted.

        Returns:
            GuardResult with decision and details of all checks

        Raises:
            Exception: If fail_open=False and guard check fails fatally
        """
        import time

        start_time = time.time()
        check_results: List[CheckResult] = []
        failed_checks: List[GuardCheck] = []

        # Normalize phone number
        normalized_number = self._normalize_phone_number(phone_number)

        try:
            # Fetch tenant configuration
            tenant_limits = await self._get_tenant_limits(tenant_id)
            partner_limits = await self._get_partner_limits(tenant_id)
            partner_id = await self._get_partner_id(tenant_id)
        except Exception as e:
            logger.error(f"Failed to load tenant configuration: {e}")
            if not self._fail_open:
                return GuardResult(
                    decision=GuardDecision.BLOCK,
                    tenant_id=tenant_id,
                    phone_number=phone_number,
                    check_results=[
                        CheckResult(
                            check=GuardCheck.TENANT_ACTIVE,
                            passed=False,
                            reason="configuration_load_error",
                            details={"error": str(e)},
                        )
                    ],
                    failed_checks=[GuardCheck.TENANT_ACTIVE],
                    total_latency_ms=0,
                )
            tenant_limits = None
            partner_limits = None
            partner_id = None

        # Define checks in priority order
        checks: List[Tuple[GuardCheck, callable]] = [
            (GuardCheck.PLATFORM_CALLS_ENABLED, self._check_platform_calls_enabled),
            (GuardCheck.TENANT_ACTIVE, self._check_tenant_active),
            (GuardCheck.PARTNER_ACTIVE, self._check_partner_active),
            (GuardCheck.SUBSCRIPTION_VALID, self._check_subscription),
            (GuardCheck.FEATURE_ENABLED, self._check_feature_enabled),
            (GuardCheck.NUMBER_VALID, self._check_number_valid),
            (GuardCheck.GEOGRAPHIC_ALLOWED, self._check_geographic),
            (GuardCheck.DNC_CHECK, self._check_dnc),
            (GuardCheck.RATE_LIMIT, self._check_rate_limit),
            (GuardCheck.CONCURRENCY_LIMIT, self._check_concurrency),
            (GuardCheck.SPEND_LIMIT, self._check_spend_limit),
            (GuardCheck.BUSINESS_HOURS, self._check_business_hours),
            (GuardCheck.VELOCITY_CHECK, self._check_velocity),
            # This check can place a hold. A refusal above must leave the balance available.
            (GuardCheck.MINUTES_QUOTA, self._check_minutes_quota),
        ]

        for check_type, check_func in checks:
            check_start = time.time()
            try:
                result = await check_func(
                    tenant_id=tenant_id,
                    phone_number=normalized_number,
                    tenant_limits=tenant_limits,
                    partner_limits=partner_limits,
                    partner_id=partner_id,
                    campaign_id=campaign_id,
                    lead_id=lead_id,
                    call_id=call_id,
                    call_type=call_type,
                    feature_required=feature_required,
                    estimated_duration_seconds=estimated_duration_seconds,
                )
                result.latency_ms = int((time.time() - check_start) * 1000)
                check_results.append(result)

                if not result.passed:
                    failed_checks.append(check_type)
                    break  # Fail fast

            except Exception as e:
                # Compliance-critical checks (DNC, spend) must FAIL CLOSED on
                # an infra error — treating an unverifiable DNC lookup as
                # "passed" lets a number that IS on the do-not-call list
                # dial through the instant the DB hiccups. Availability
                # checks (rate limiter, concurrency, etc.) legitimately keep
                # failing open: a transient infra error there should degrade
                # gracefully, not block otherwise-compliant calls.
                fail_closed = check_type in _FAIL_CLOSED_ON_ERROR_CHECKS
                logger.warning(
                    f"Guard check {check_type} error "
                    f"({'BLOCKING (fail-closed)' if fail_closed else 'treating as passed'}): {e}"
                )
                error_result = CheckResult(
                    check=check_type,
                    passed=not fail_closed,
                    latency_ms=int((time.time() - check_start) * 1000),
                    reason=(
                        "metering_unavailable"
                        if check_type == GuardCheck.MINUTES_QUOTA
                        else f"check_error_blocked: {str(e)}"
                        if fail_closed
                        else f"check_error_skipped: {str(e)}"
                    ),
                )
                check_results.append(error_result)
                if fail_closed:
                    failed_checks.append(check_type)
                    break  # Fail fast, same as a genuine compliance failure.
                # Do NOT add to failed_checks — infrastructure errors should
                # not block calls.  Only genuine check failures (passed=False
                # returned by the check function) should block/queue/throttle.

        total_latency_ms = int((time.time() - start_time) * 1000)

        # Determine decision
        queue_position = None
        retry_after_seconds = None

        if not failed_checks:
            decision = GuardDecision.ALLOW
        elif GuardCheck.CONCURRENCY_LIMIT in failed_checks:
            # Check if queue available
            if tenant_limits and tenant_limits.max_queue_size > 0:
                decision = GuardDecision.QUEUE
                queue_position = await self._get_queue_position(tenant_id)
            else:
                decision = GuardDecision.BLOCK
        elif GuardCheck.RATE_LIMIT in failed_checks or check_results[-1].details.get("throttle"):
            decision = GuardDecision.THROTTLE
            retry_after_seconds = self._get_retry_after_seconds(check_results)
        else:
            decision = GuardDecision.BLOCK

        result = GuardResult(
            decision=decision,
            tenant_id=tenant_id,
            phone_number=phone_number,
            check_results=check_results,
            failed_checks=failed_checks,
            total_latency_ms=total_latency_ms,
            queue_position=queue_position,
            retry_after_seconds=retry_after_seconds,
        )

        # Log decision asynchronously (don't block response)
        try:
            await self._log_decision(result, partner_id)
        except Exception as e:
            logger.warning(f"Failed to log guard decision: {e}")

        return result

    # -------------------------------------------------------------------------
    # Guard Check Methods
    # -------------------------------------------------------------------------

    async def _check_platform_calls_enabled(
        self,
        tenant_id: str,
        call_type: str = "outbound",
        **kwargs,
    ) -> CheckResult:
        """Enforce the platform operator's persisted emergency pause.

        Inbound calls and transfers are deliberately unaffected: the control is
        labelled "Pause outbound calls" and must not make an inbound support
        number unreachable or break a call already in progress.
        """
        if call_type != "outbound":
            return CheckResult(
                check=GuardCheck.PLATFORM_CALLS_ENABLED,
                passed=True,
                reason="not_outbound",
            )

        state = await get_outbound_call_pause(self._db_pool)
        return CheckResult(
            check=GuardCheck.PLATFORM_CALLS_ENABLED,
            passed=not state.paused,
            reason="platform_outbound_calls_paused" if state.paused else None,
            details={
                "paused_at": state.paused_at.isoformat() if state.paused_at else None,
                "reason": state.reason,
            },
        )

    async def _check_tenant_active(self, tenant_id: str, **kwargs) -> CheckResult:
        """Read current tenant, formal parent and active holds before admission."""
        try:
            # The formal parent/audit rows belong to another tenant. Use the
            # existing service read with an explicit bound tenant predicate;
            # child-scoped RLS would hide required authority evidence.
            async with acquire_with_tenant(self._db_pool, None) as conn:
                authority = await read_call_authority(conn, tenant_id)
            return CheckResult(check=GuardCheck.TENANT_ACTIVE,
                               passed=authority.allowed, reason=authority.reason)
        except Exception as e:
            # Missing formal schema is unknown authority, not a compatibility
            # permission. The dialer already defers this transient vocabulary.
            return _check_unavailable(GuardCheck.TENANT_ACTIVE, e)

    async def _check_partner_active(
        self,
        tenant_id: str,
        partner_id: Optional[str] = None,
        partner_limits: Optional[PartnerLimits] = None,
        **kwargs,
    ) -> CheckResult:
        """Check if partner (if applicable) is active."""
        if not partner_id:
            return CheckResult(
                check=GuardCheck.PARTNER_ACTIVE,
                passed=True,
                reason="no_partner",
            )

        try:
            async with self._db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT id, subscription_status
                    FROM tenants
                    WHERE id = $1
                    """,
                    partner_id,
                )

                if not row:
                    return CheckResult(
                        check=GuardCheck.PARTNER_ACTIVE,
                        passed=False,
                        reason="partner_not_found",
                    )

                status = canonical_subscription_status(row.get("subscription_status") or "active")
                if subscription_status_is_blocked(status, TENANT_BLOCKED_STATUSES):
                    return CheckResult(
                        check=GuardCheck.PARTNER_ACTIVE,
                        passed=False,
                        reason=f"partner_{status}",
                    )

                return CheckResult(
                    check=GuardCheck.PARTNER_ACTIVE,
                    passed=True,
                )
        except Exception as e:
            if not _is_missing_schema_error(e):
                return _check_unavailable(GuardCheck.PARTNER_ACTIVE, e)
            logger.debug(f"partner active check skipped (schema missing): {e}")
            return CheckResult(
                check=GuardCheck.PARTNER_ACTIVE,
                passed=True,
                reason=_SCHEMA_CHECK_SKIPPED,
            )

    async def _check_subscription(self, tenant_id: str, **kwargs) -> CheckResult:
        """Check if tenant has valid subscription/billing status.

        Cached in Redis for 60s (guard:subscription:{tenant_id}) — subscription
        status changes infrequently (billing webhook / admin action) and this
        check runs on every call attempt. Both ALLOW and DENY outcomes are
        cached; the exact reason/details are cached too so a cache hit returns
        a result indistinguishable from a fresh DB read. Any Redis error
        (get or set) falls through to the DB check — we never fail open to
        "allowed" on a cache failure, only fail open to the source of truth.
        """
        cache_key = f"guard:subscription:{tenant_id}"

        if self._redis:
            try:
                cached = await self._redis.get(cache_key)
                if cached:
                    data = json.loads(cached)
                    return CheckResult(
                        check=GuardCheck.SUBSCRIPTION_VALID,
                        passed=data["passed"],
                        reason=data.get("reason"),
                        details=data.get("details") or {},
                    )
            except Exception as e:
                logger.debug(f"subscription cache read failed, falling through to DB: {e}")

        result = await self._check_subscription_uncached(tenant_id)

        # Never cache a degraded answer: an error ("check_error_blocked") would
        # hold the tenant blocked for 60 s after the database recovered, and a
        # skipped schema check is not a verdict about the tenant at all.
        degraded = (result.reason or "").startswith((_CHECK_ERROR_BLOCKED, _SCHEMA_CHECK_SKIPPED))
        if self._redis and not degraded:
            try:
                await self._redis.setex(
                    cache_key,
                    60,
                    json.dumps(
                        {
                            "passed": result.passed,
                            "reason": result.reason,
                            "details": result.details,
                        }
                    ),
                )
            except Exception as e:
                logger.debug(f"subscription cache write failed: {e}")

        return result

    async def _check_subscription_uncached(
        self,
        tenant_id: str,
    ) -> CheckResult:
        """Uncached subscription/billing status check — see _check_subscription
        for the caching wrapper. Kept as a separate method so the DB read path
        stays identical to before caching was added."""
        try:
            async with self._db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT subscription_status
                    FROM tenants
                    WHERE id = $1
                    """,
                    tenant_id,
                )

                if not row:
                    return CheckResult(
                        check=GuardCheck.SUBSCRIPTION_VALID,
                        passed=False,
                        reason="tenant_not_found",
                    )

                status = canonical_subscription_status(row.get("subscription_status") or "active")

                if subscription_status_is_blocked(status, SUBSCRIPTION_BLOCKED_STATUSES):
                    return CheckResult(
                        check=GuardCheck.SUBSCRIPTION_VALID,
                        passed=False,
                        reason=f"subscription_{status}",
                    )

                return CheckResult(
                    check=GuardCheck.SUBSCRIPTION_VALID,
                    passed=True,
                    details={"status": status},
                )
        except Exception as e:
            if not _is_missing_schema_error(e):
                return _check_unavailable(GuardCheck.SUBSCRIPTION_VALID, e)
            logger.debug(f"subscription check skipped (column may not exist): {e}")
            return CheckResult(
                check=GuardCheck.SUBSCRIPTION_VALID,
                passed=True,
                reason=_SCHEMA_CHECK_SKIPPED,
            )

    async def _check_feature_enabled(
        self,
        tenant_id: str,
        tenant_limits: Optional[TenantCallLimits] = None,
        partner_limits: Optional[PartnerLimits] = None,
        feature_required: Optional[str] = None,
        **kwargs,
    ) -> CheckResult:
        """Check if required feature is enabled."""
        if not feature_required:
            return CheckResult(
                check=GuardCheck.FEATURE_ENABLED,
                passed=True,
                reason="no_feature_required",
            )

        # Check tenant-level feature disable list
        if tenant_limits and feature_required in tenant_limits.features_disabled:
            return CheckResult(
                check=GuardCheck.FEATURE_ENABLED,
                passed=False,
                reason=f"feature_disabled_for_tenant: {feature_required}",
            )

        # Check partner feature blacklist
        if partner_limits and partner_limits.feature_blacklist:
            if feature_required in partner_limits.feature_blacklist:
                return CheckResult(
                    check=GuardCheck.FEATURE_ENABLED,
                    passed=False,
                    reason=f"feature_blacklisted_by_partner: {feature_required}",
                )

        # Check partner feature whitelist (if set, feature must be in it)
        if partner_limits and partner_limits.feature_whitelist:
            if feature_required not in partner_limits.feature_whitelist:
                return CheckResult(
                    check=GuardCheck.FEATURE_ENABLED,
                    passed=False,
                    reason=f"feature_not_whitelisted_by_partner: {feature_required}",
                )

        # Check tenant feature enable list
        if tenant_limits and tenant_limits.features_enabled:
            if feature_required in tenant_limits.features_enabled:
                return CheckResult(
                    check=GuardCheck.FEATURE_ENABLED,
                    passed=True,
                    details={"feature": feature_required},
                )

        # Default: allow if not explicitly disabled
        return CheckResult(
            check=GuardCheck.FEATURE_ENABLED,
            passed=True,
            reason="feature_default_allowed",
        )

    async def check_transfer_destination(
        self, tenant_id: str, phone_number: str
    ) -> CheckResult:
        """Destination rules for a number a call is transferred to.

        Runs the same number-validity (E.164, premium-rate refused) and
        geographic (blocked prefixes / countries, allow-list) checks a normal
        outbound call passes, with the tenant's own limits. No DNC, rate,
        velocity or concurrency checks: the number is the customer's own
        staff line. Fails CLOSED when the limits cannot be read.
        """
        try:
            tenant_limits = await self._get_tenant_limits(str(tenant_id))
        except Exception as exc:  # noqa: BLE001 - uncertain policy refuses
            logger.warning("transfer destination limits unreadable: %s", type(exc).__name__)
            tenant_limits = None
        if tenant_limits is None:
            return CheckResult(
                check=GuardCheck.GEOGRAPHIC_ALLOWED, passed=False, reason="limits_unavailable"
            )
        number = self._normalize_phone_number(phone_number)
        for check in (self._check_number_valid, self._check_geographic):
            result = await check(phone_number=number, tenant_limits=tenant_limits)
            if not result.passed:
                return result
        return result

    async def check_transfer_minutes(
        self, tenant_id: str, call_id: Optional[str] = None
    ) -> CheckResult:
        """The tenant still has minutes for the second phone leg (fails closed)."""
        try:
            return await self._check_minutes_quota(str(tenant_id), call_id=call_id)
        except Exception:  # noqa: BLE001 - uncertain metering refuses
            return CheckResult(
                check=GuardCheck.MINUTES_QUOTA, passed=False, reason="metering_unavailable"
            )

    async def _check_number_valid(self, phone_number: str, **kwargs) -> CheckResult:
        """Check if phone number is valid E.164 format."""
        if not phone_number:
            return CheckResult(
                check=GuardCheck.NUMBER_VALID,
                passed=False,
                reason="phone_number_missing",
            )

        if not _E164_RE.match(phone_number):
            return CheckResult(
                check=GuardCheck.NUMBER_VALID,
                passed=False,
                reason="invalid_e164_format",
                details={"received": phone_number},
            )

        # A premium-rate line costs far more per minute than a normal call and
        # is the classic toll-fraud target: an uploaded lead list must never
        # make the dialer call one (QA F2-14).
        if _is_premium_rate(phone_number):
            return CheckResult(
                check=GuardCheck.NUMBER_VALID,
                passed=False,
                reason="premium_rate_destination",
            )

        return CheckResult(
            check=GuardCheck.NUMBER_VALID,
            passed=True,
        )

    async def _check_rate_limit(
        self,
        tenant_id: str,
        tenant_limits: Optional[TenantCallLimits] = None,
        partner_id: Optional[str] = None,
        partner_limits: Optional[PartnerLimits] = None,
        call_id: Optional[str] = None,
        call_type: Optional[str] = None,
        **kwargs,
    ) -> CheckResult:
        """Check rate limits using TelephonyRateLimiter."""
        if not tenant_limits:
            return CheckResult(
                check=GuardCheck.RATE_LIMIT,
                passed=True,
                reason="no_limits_configured",
            )

        # The limiter's tables are FORCE RLS: without the tenant scope the
        # event insert fails its WITH CHECK once the role loses BYPASSRLS.
        async with acquire_with_tenant(self._db_pool, str(tenant_id)) as conn:
            decision = await self._rate_limiter.evaluate(
                conn=conn,
                tenant_id=tenant_id,
                policy_scope="calls",
                metric_key="initiate",
            )

        if decision.action == RateLimitAction.ALLOW and call_type == "outbound":
            over = await check_volume_limits(
                self._db_pool,
                tenant_id=tenant_id,
                tenant_limits=tenant_limits,
                partner_id=partner_id,
                partner_limits=partner_limits,
                call_id=call_id,
                concurrency_limiter=self._concurrency_limiter,
            )
            if over:
                return CheckResult(
                    check=GuardCheck.RATE_LIMIT,
                    passed=False,
                    reason=f"{over['window']}: {over['count']}/{over['limit']}",
                    details=over,
                )

        return CheckResult(
            check=GuardCheck.RATE_LIMIT,
            passed=decision.action == RateLimitAction.ALLOW,
            reason=None if decision.action == RateLimitAction.ALLOW else decision.reason,
            details={
                "action": decision.action.value,
                "counter": decision.counter_value,
                "threshold": decision.threshold_value,
            },
        )

    async def _check_concurrency(
        self, tenant_id: str, tenant_limits: Optional[TenantCallLimits] = None, **kwargs
    ) -> CheckResult:
        """Check concurrency limits."""
        if not tenant_limits:
            return CheckResult(
                check=GuardCheck.CONCURRENCY_LIMIT,
                passed=True,
                reason="no_limits_configured",
            )

        # Get current status without acquiring lease. Leases are FORCE RLS:
        # an unscoped read counts 0 and the cap could never trip.
        async with acquire_with_tenant(self._db_pool, str(tenant_id)) as conn:
            status = await self._concurrency_limiter.get_status(
                conn=conn,
                tenant_id=tenant_id,
            )

        max_calls = tenant_limits.max_concurrent_calls
        current_calls = status["active_calls"]

        return CheckResult(
            check=GuardCheck.CONCURRENCY_LIMIT,
            passed=current_calls < max_calls,
            reason=(
                None
                if current_calls < max_calls
                else f"concurrency_limit: {current_calls}/{max_calls}"
            ),
            details={
                "active_calls": current_calls,
                "max_calls": max_calls,
            },
        )

    async def _check_geographic(
        self, phone_number: str, tenant_limits: Optional[TenantCallLimits] = None, **kwargs
    ) -> CheckResult:
        """Check if destination is in allowed countries."""
        country_code = self._extract_country_code(phone_number)

        if not tenant_limits:
            return CheckResult(
                check=GuardCheck.GEOGRAPHIC_ALLOWED,
                passed=True,
                details={"country_code": country_code},
            )

        # Active settings may predate validation at the administration API.
        try:
            blocked = {validate_country(code) for code in tenant_limits.blocked_country_codes}
            allowed = {validate_country(code) for code in tenant_limits.allowed_country_codes}
            prefixes = [validate_dial_prefix(prefix) for prefix in tenant_limits.blocked_prefixes]
        except (TypeError, ValueError):
            return CheckResult(
                check=GuardCheck.GEOGRAPHIC_ALLOWED,
                passed=False,
                reason=f"{_CHECK_ERROR_BLOCKED}: invalid_destination_policy",
            )

        # Check blocked prefixes first
        for prefix in prefixes:
            if phone_number.startswith(prefix):
                return CheckResult(
                    check=GuardCheck.GEOGRAPHIC_ALLOWED,
                    passed=False,
                    reason=f"blocked_prefix: {prefix}",
                )

        # Country still unknown: an allow-list cannot be satisfied, so refuse;
        # with no allow-list nothing is restricted and the call passes as before.
        if not country_code and allowed:
            return CheckResult(
                check=GuardCheck.GEOGRAPHIC_ALLOWED,
                passed=False,
                reason="country_not_allowed: unknown",
            )
        if not country_code:
            return CheckResult(
                check=GuardCheck.GEOGRAPHIC_ALLOWED,
                passed=True,
                reason="country_code_unknown",
            )

        # Check blocked country codes
        if country_code in blocked:
            return CheckResult(
                check=GuardCheck.GEOGRAPHIC_ALLOWED,
                passed=False,
                reason=f"blocked_country: {country_code}",
            )

        # Check allowed country codes (if set, must be in list)
        if allowed and country_code not in allowed:
            return CheckResult(
                check=GuardCheck.GEOGRAPHIC_ALLOWED,
                passed=False,
                reason=f"country_not_allowed: {country_code}",
            )

        return CheckResult(
            check=GuardCheck.GEOGRAPHIC_ALLOWED,
            passed=True,
            details={"country_code": country_code},
        )

    async def _check_dnc(
        self, tenant_id: str, phone_number: str, lead_id: Optional[str] = None, **kwargs
    ) -> CheckResult:
        """Check Do-Not-Call suppression: the per-lead flag, then the list.

        Two DISTINCT mechanisms, both enforced here:

          * ``leads.do_not_call`` — the per-contact suppression flag the CSV
            import and the manual contact form write (migration 0020). It is
            ADDITIVE to the list below, never a replacement.
          * ``dnc_entries`` — the tenant's DNC *list*, keyed by normalised
            phone number.

        ``campaign_service._get_pending_leads`` already excludes flagged leads
        at the selection boundary, so a flagged lead is never enqueued. This
        check is defence in depth for the jobs that were created BEFORE the
        flag was set and are still sitting in Redis (scheduled-set promotion,
        crash-orphan reclaim) — those re-enqueue an existing job without
        re-reading the lead.
        """
        try:
            # This query intentionally includes platform-global DNC rows
            # (tenant_id IS NULL), so use bypass with explicit tenant predicates.
            async with acquire_with_tenant(self._db_pool, None) as conn:
                # Per-lead suppression flag. Only queried on the dialer path,
                # which is the only caller that knows a lead_id.
                #
                # `AND do_not_call` keeps the predicate on the bare column so
                # the partial index idx_leads_do_not_call ON leads (tenant_id)
                # WHERE do_not_call is usable, and gives NULL-as-not-flagged
                # for free (`x IS TRUE` semantics) — COALESCE(...) here would
                # cost the index and change nothing else. tenant_id is an
                # explicit predicate because the prod app role is
                # superuser+BYPASSRLS; RLS alone is not enforcement.
                if lead_id:
                    lead_row = await conn.fetchrow(
                        """
                        SELECT id
                        FROM leads
                        WHERE id = $1
                          AND tenant_id = $2
                          AND do_not_call
                        LIMIT 1
                        """,
                        str(lead_id),
                        tenant_id,
                    )
                    if lead_row:
                        return CheckResult(
                            check=GuardCheck.DNC_CHECK,
                            passed=False,
                            reason="lead_marked_do_not_call",
                            details={"lead_id": str(lead_id)},
                        )

                # Check tenant-specific DNC
                row = await conn.fetchrow(
                    """
                    SELECT id, source, reason
                    FROM dnc_entries
                    WHERE (tenant_id = $1 OR tenant_id IS NULL)
                      AND normalized_number = $2
                      AND (expires_at IS NULL OR expires_at > NOW())
                    LIMIT 1
                    """,
                    tenant_id,
                    phone_number,
                )

                if row:
                    return CheckResult(
                        check=GuardCheck.DNC_CHECK,
                        passed=False,
                        reason=f"number_on_dnc_list: {row['source']}",
                        details={
                            "dnc_entry_id": str(row["id"]),
                            "source": row["source"],
                            "reason": row.get("reason"),
                        },
                    )
        except asyncpg.PostgresError as e:
            # FAIL CLOSED: a DNC lookup that errors is not proof the number
            # is clean — it's proof we couldn't check. Compliance (TCPA/DNC)
            # must never be waved through on a DB error. This used to
            # `return CheckResult(passed=True)` here, which meant any
            # transient DB blip (or the dnc_entries table genuinely missing)
            # silently allowed a DNC-listed number to dial.
            logger.warning(
                f"dnc_entries query failed — failing CLOSED (blocking) "
                f"rather than allowing an unverified number to dial: {e}"
            )
            return CheckResult(
                check=GuardCheck.DNC_CHECK,
                passed=False,
                reason=f"dnc_check_unavailable: {str(e)}",
                details={"error": str(e)},
            )

        return CheckResult(
            check=GuardCheck.DNC_CHECK,
            passed=True,
        )

    async def _check_spend_limit(
        self,
        tenant_id: str,
        tenant_limits: Optional[TenantCallLimits] = None,
        estimated_duration_seconds: Optional[int] = None,
        **kwargs,
    ) -> CheckResult:
        """Check monthly spend limit."""
        if not tenant_limits or tenant_limits.monthly_spend_cap is None:
            return CheckResult(
                check=GuardCheck.SPEND_LIMIT,
                passed=True,
                reason="no_spend_cap",
            )

        # Simple check - in production, you'd estimate cost based on destination
        # Coerce defensively (belt-and-suspenders on top of the float cast in
        # _get_tenant_limits): asyncpg NUMERIC columns surface as
        # decimal.Decimal, and `Decimal + float` / `Decimal > float` both
        # raise TypeError. Without this, a tenant with ANY spend cap
        # configured would raise on every evaluation, and since SPEND_LIMIT
        # is in _FAIL_CLOSED_ON_ERROR_CHECKS, that TypeError would fail
        # closed and block every call for that tenant -- not just calls that
        # are actually over cap.
        # Nothing in the app accrues monthly_spend_used, so on its own it is a
        # constant 0.0 and the cap could never trip. Derive this month's spend
        # from the settled-minutes meter at the same per-minute rate the
        # estimate below uses; keep the stored figure as a floor. A meter
        # failure raises, and SPEND_LIMIT fails closed on error.
        from app.domain.services.minutes_quota import compute_minutes_status

        async with acquire_with_tenant(self._db_pool, str(tenant_id)) as conn:
            quota = await compute_minutes_status(conn, str(tenant_id))
        quota.require_available()
        metered_spend = (quota.used_minutes or 0) * _ESTIMATED_COST_PER_MINUTE
        current_spend = max(float(tenant_limits.monthly_spend_used or 0), metered_spend)
        cap = float(tenant_limits.monthly_spend_cap)

        # Estimate call cost (simplified - $0.05/minute)
        estimated_cost = (estimated_duration_seconds or 60) / 60 * _ESTIMATED_COST_PER_MINUTE

        if current_spend + estimated_cost > cap:
            return CheckResult(
                check=GuardCheck.SPEND_LIMIT,
                passed=False,
                reason=f"spend_cap_exceeded: ${current_spend:.2f}/${cap:.2f}",
                details={
                    "current_spend": current_spend,
                    "spend_cap": cap,
                    "estimated_cost": estimated_cost,
                },
            )

        return CheckResult(
            check=GuardCheck.SPEND_LIMIT,
            passed=True,
            details={
                "current_spend": current_spend,
                "spend_cap": cap,
                "remaining": cap - current_spend,
            },
        )

    async def _check_minutes_quota(
        self,
        tenant_id: str,
        tenant_limits: Optional[TenantCallLimits] = None,
        estimated_duration_seconds: Optional[int] = None,
        **kwargs,
    ) -> CheckResult:
        """Use the canonical live allowance; uncertainty defers new admission."""
        try:
            from app.domain.services.minutes_quota import (
                compute_minutes_status,
                inflight_outbound_minutes,
            )
            async with acquire_with_tenant(self._db_pool, str(tenant_id)) as conn:
                from app.domain.services.appsumo.admission import admission_policy

                policy = await admission_policy(conn, tenant_id)
                if policy.refusal:
                    return CheckResult(check=GuardCheck.MINUTES_QUOTA, passed=False,
                                       reason=policy.refusal, details={"minutes_state": "unavailable"})
                quota = await compute_minutes_status(conn, str(tenant_id))
                inflight, inflight_minutes = (
                    (0, 0) if quota.unlimited or quota.state == "unavailable"
                    else await inflight_outbound_minutes(
                        conn, str(tenant_id), exclude_call_id=kwargs.get("call_id"),
                    )
                )
            quota.require_available()
        except Exception:
            return CheckResult(check=GuardCheck.MINUTES_QUOTA, passed=False,
                               reason="metering_unavailable", details={"minutes_state": "unavailable"})
        if quota.unlimited:
            return CheckResult(check=GuardCheck.MINUTES_QUOTA, passed=True,
                               reason="verified_unlimited", details={"minutes_state": "unlimited"})
        allocated, used = quota.allocated, quota.used_minutes
        if policy.atomic_reservation and estimated_duration_seconds is not None and (
            type(estimated_duration_seconds) is not int or estimated_duration_seconds < 1
        ):
            return CheckResult(check=GuardCheck.MINUTES_QUOTA, passed=False,
                               reason="metering_unavailable", details={"minutes_state": "unavailable"})

        # Round this call's minutes UP (carriers bill per started minute).
        est_minutes = -(-(estimated_duration_seconds or 60) // 60)  # ceil division

        # Calls already dialled but not yet settled have NULL duration, so
        # `used` cannot see them: reserve at least one estimate for each, and
        # the minutes a long live call has already run.
        reserved = max(inflight * est_minutes, inflight_minutes)

        redis = getattr(self, "_redis", None)
        over = used + reserved + est_minutes > allocated
        requires_store = policy.atomic_reservation
        if requires_store and not over and (redis is None or est_minutes < 1):
            return CheckResult(check=GuardCheck.MINUTES_QUOTA, passed=False,
                               reason="metering_unavailable", details={"minutes_state": "unavailable"})
        if redis is not None and not over:
            # Atomic per-tenant check-and-reserve: concurrent evaluations
            # before any calls row exists must not all pass the same room.
            try:
                if requires_store:
                    from app.domain.services.appsumo.reservations import reserve_deal_minutes as reserve_minutes
                else:
                    from app.domain.services.minutes_quota import reserve_outbound_minutes as reserve_minutes
                # The dialer and the bridge re-check both pass the lead, so one
                # call keeps one reservation across the two evaluations.
                member = str(kwargs.get("lead_id") or kwargs.get("call_id")
                             or kwargs.get("job_id") or uuid4())
                over = not await reserve_minutes(
                    redis, str(tenant_id), member, used=used,
                    reserved_inflight=reserved, est_minutes=est_minutes,
                    allocated=allocated,
                )
            except Exception as exc:
                if requires_store:
                    logger.warning("deal_minutes_reservation_unavailable error_type=%s", type(exc).__name__)
                    return CheckResult(check=GuardCheck.MINUTES_QUOTA, passed=False,
                                       reason="metering_unavailable", details={"minutes_state": "unavailable"})
                logger.warning(
                    "minutes_reservation_unavailable tenant=%s error_type=%s; using non-atomic check",
                    tenant_id, type(exc).__name__)
        if over:
            return CheckResult(
                check=GuardCheck.MINUTES_QUOTA,
                passed=False,
                reason=f"minutes_quota_exhausted: {used}/{allocated} used",
                details={
                    "minutes_used": used,
                    "minutes_allocated": allocated,
                    "estimated_minutes": est_minutes,
                    "inflight_calls": inflight,
                    "reserved_minutes": reserved,
                },
            )

        return CheckResult(
            check=GuardCheck.MINUTES_QUOTA,
            passed=True,
            details={
                "minutes_used": used,
                "minutes_allocated": allocated,
                "remaining": allocated - used,
            },
        )

    async def _check_business_hours(
        self,
        tenant_id: str,
        phone_number: str = "",
        tenant_limits: Optional[TenantCallLimits] = None,
        **kwargs,
    ) -> CheckResult:
        """Check business hours restriction.

        T1.5 — uses the CALLEE's timezone (resolved from the
        destination E.164) rather than the tenant's. TCPA measures
        business hours at the caller-receiving end, not the
        caller-placing end. The tenant's configured timezone is kept
        as a last-resort fallback when the callee's tz can't be
        determined (unknown country, short code, lookup failure).
        """
        if not tenant_limits or not tenant_limits.respect_business_hours:
            return CheckResult(
                check=GuardCheck.BUSINESS_HOURS,
                passed=True,
                reason="business_hours_not_enforced",
            )

        start = tenant_limits.business_hours_start
        end = tenant_limits.business_hours_end
        if start is None or end is None:
            return CheckResult(
                check=GuardCheck.BUSINESS_HOURS,
                passed=False,
                reason=f"{_CHECK_ERROR_BLOCKED}: incomplete_business_hours",
            )

        # `datetime` is imported at module level (line 41); re-importing
        # locally would shadow test patches on the module namespace.
        import pytz
        from app.domain.services.phone_timezone import resolve_timezone

        tenant_tz = tenant_limits.business_hours_timezone
        # Resolve callee's tz; falls back to tenant's if unknown so the
        # check never accidentally skips because of a lookup failure.
        callee_tz_name = await resolve_timezone(
            phone_number,
            redis_client=self._redis,
            tenant_fallback_tz=tenant_tz,
        )
        try:
            tz = pytz.timezone(callee_tz_name)
            tz_used = callee_tz_name
        except pytz.UnknownTimeZoneError:
            try:
                tz = pytz.timezone(tenant_tz)
                tz_used = tenant_tz
            except pytz.UnknownTimeZoneError:
                return CheckResult(
                    check=GuardCheck.BUSINESS_HOURS,
                    passed=False,
                    reason=f"{_CHECK_ERROR_BLOCKED}: unknown_business_hours_zone",
                )

        now = datetime.now(tz)
        current_time = now.time()

        if start <= end:
            # Normal range (e.g., 9 AM to 5 PM)
            in_business_hours = start <= current_time <= end
        else:
            # Overnight range (e.g., 10 PM to 6 AM)
            in_business_hours = current_time >= start or current_time <= end

        if not in_business_hours:
            return CheckResult(
                check=GuardCheck.BUSINESS_HOURS,
                passed=False,
                reason="outside_business_hours",
                details={
                    "current_time": current_time.isoformat(),
                    "business_hours": f"{start.isoformat()}-{end.isoformat()}",
                    "timezone": tz_used,
                    "tz_source": (
                        "callee"
                        if tz_used == callee_tz_name and callee_tz_name != tenant_tz
                        else "tenant_fallback"
                    ),
                    "phone_number": phone_number,
                },
            )

        return CheckResult(
            check=GuardCheck.BUSINESS_HOURS,
            passed=True,
            details={
                "timezone": tz_used,
                "tz_source": (
                    "callee"
                    if tz_used == callee_tz_name and callee_tz_name != tenant_tz
                    else "tenant_fallback"
                ),
            },
        )

    async def _check_velocity(
        self,
        tenant_id: str,
        phone_number: Optional[str] = None,
        call_id: Optional[str] = None,
        call_type: Optional[str] = None,
        **kwargs,
    ) -> CheckResult:
        """Recent abuse events, then the staff-written fraud rules."""
        try:
            async with acquire_with_tenant(self._db_pool, str(tenant_id)) as conn:
                recent_events = await conn.fetchval(
                    """
                    SELECT COUNT(*)
                    FROM abuse_events
                    WHERE tenant_id = $1
                      AND created_at > NOW() - INTERVAL '1 hour'
                      AND severity IN ('high', 'critical')
                      AND resolved_at IS NULL
                      AND COALESCE(action_details->>'source', '')
                          NOT IN ('abuse_observer', 'abuse_rule')
                    """,
                    tenant_id,
                )

                if recent_events and recent_events > 0:
                    return CheckResult(
                        check=GuardCheck.VELOCITY_CHECK,
                        passed=False,
                        reason=f"recent_abuse_events: {recent_events}",
                        details={"recent_high_severity_events": recent_events},
                    )
        except asyncpg.PostgresError as e:
            # Only a deployment without the table may skip this check. Any
            # other error says nothing about abuse; raise so evaluate() blocks
            # (VELOCITY_CHECK fails closed) instead of passing the call.
            if not _is_missing_schema_error(e):
                raise
            logger.debug(f"abuse_events query failed (table may not exist): {e}")

        if call_type == "outbound":
            try:
                stop = await check_abuse_rules(
                    self._db_pool,
                    self._redis,
                    tenant_id=tenant_id,
                    phone_number=phone_number,
                    call_id=call_id,
                )
            except asyncpg.PostgresError as e:
                if not _is_missing_schema_error(e):
                    raise
                logger.debug(f"abuse rules skipped (schema missing): {e}")
                stop = None
            if stop:
                return CheckResult(
                    check=GuardCheck.VELOCITY_CHECK,
                    passed=False,
                    reason=f"abuse_rule: {stop['rule_type']}",
                    details={**stop, "throttle": stop["action"] == "throttle"},
                )

        return CheckResult(
            check=GuardCheck.VELOCITY_CHECK,
            passed=True,
        )

    # -------------------------------------------------------------------------
    # Helper Methods
    # -------------------------------------------------------------------------

    def _normalize_phone_number(self, phone_number: str, default_country: str = "US") -> str:
        """Use the DNC parser; invalid destinations become an undialable key."""
        return normalize_suppression_key(phone_number, default_country)

    def _extract_country_code(self, phone_number: str) -> Optional[str]:
        """Extract ISO country code from E.164 phone number."""
        if not phone_number.startswith("+"):
            return None

        # A shared prefix alone cannot distinguish Canada from the US, or
        # Kazakhstan from Russia. Prefer the full number's validated region.
        region = region_of_e164(phone_number)
        if region:
            return region

        # Preserve historical prefix-only lookups for incomplete numbers.
        country_mappings = {
            "+1": "US",  # US/Canada
            "+44": "GB",  # UK
            "+33": "FR",  # France
            "+49": "DE",  # Germany
            "+39": "IT",  # Italy
            "+34": "ES",  # Spain
            "+31": "NL",  # Netherlands
            "+32": "BE",  # Belgium
            "+41": "CH",  # Switzerland
            "+43": "AT",  # Austria
            "+46": "SE",  # Sweden
            "+47": "NO",  # Norway
            "+45": "DK",  # Denmark
            "+358": "FI",  # Finland
            "+48": "PL",  # Poland
            "+420": "CZ",  # Czech Republic
            "+36": "HU",  # Hungary
            "+30": "GR",  # Greece
            "+353": "IE",  # Ireland
            "+351": "PT",  # Portugal
            "+61": "AU",  # Australia
            "+64": "NZ",  # New Zealand
            "+81": "JP",  # Japan
            "+82": "KR",  # South Korea
            "+86": "CN",  # China
            "+91": "IN",  # India
            "+92": "PK",  # Pakistan
            "+880": "BD",  # Bangladesh
            "+234": "NG",  # Nigeria
            "+84": "VN",  # Vietnam
            "+62": "ID",  # Indonesia
            "+55": "BR",  # Brazil
            "+52": "MX",  # Mexico
            "+54": "AR",  # Argentina
            "+56": "CL",  # Chile
            "+57": "CO",  # Colombia
            "+27": "ZA",  # South Africa
            "+20": "EG",  # Egypt
            "+971": "AE",  # UAE
            "+966": "SA",  # Saudi Arabia
            "+65": "SG",  # Singapore
            "+852": "HK",  # Hong Kong
            "+886": "TW",  # Taiwan
            "+7": "RU",  # Russia
            "+380": "UA",  # Ukraine
            "+90": "TR",  # Turkey
            "+98": "IR",  # Iran
            "+963": "SY",  # Syria
        }

        # Try longest prefixes first
        for prefix in sorted(country_mappings.keys(), key=len, reverse=True):
            if phone_number.startswith(prefix):
                return country_mappings[prefix]

        return None

    async def _plan_concurrent_calls(self, tenant_id: str) -> Optional[int]:
        """Simultaneous calls sold with the tenant's plan.

        None when the tenant has no plan, the plan carries no usable number,
        or the lookup fails: a failed lookup must never block a call, so the
        caller keeps the default in every one of those cases.
        """
        try:
            async with acquire_with_tenant(self._db_pool, str(tenant_id)) as conn:
                value = await conn.fetchval(
                    """
                    SELECT p.concurrent_calls
                    FROM tenants t
                    JOIN plans p ON p.id = t.plan_id
                    WHERE t.id = $1
                    """,
                    tenant_id,
                )
        except Exception as exc:  # noqa: BLE001 - never block a call on this lookup
            logger.warning("plan concurrency lookup failed, using the default: %s", type(exc).__name__)
            return None
        if type(value) is int and 1 <= value <= 1000:
            return value
        return None

    @staticmethod
    def _policy_revision(row) -> Optional[str]:
        if not row or row.get("id") is None or row.get("updated_at") is None:
            return None
        return f"{row['id']}:{row['updated_at'].isoformat()}"

    async def _get_tenant_limits(self, tenant_id: str) -> Optional[TenantCallLimits]:
        """Only reuse a complete snapshot of the current active policy."""
        cache_key = f"callguard:limits:tenant:{tenant_id}"

        candidate = None
        revision = None
        if self._redis:
            try:
                cached = await self._redis.get(cache_key)
                if cached:
                    data = json.loads(cached)
                    revision = data.pop("policy_revision", None)
                    if revision and data.keys() == TenantCallLimits.__dataclass_fields__.keys():
                        for name in ("business_hours_start", "business_hours_end"):
                            if data[name] is not None:
                                data[name] = time.fromisoformat(data[name])
                        candidate = TenantCallLimits(**data)
            except Exception:
                candidate = None

        try:
            async with acquire_with_tenant(self._db_pool, str(tenant_id)) as conn:
                if candidate is not None:
                    # An edit can replace the row or update it in place. A
                    # delayed cache write from an earlier call cannot undo it.
                    current = await conn.fetchrow(
                        """
                        SELECT id, updated_at
                        FROM tenant_call_limits
                        WHERE tenant_id = $1 AND is_active = TRUE
                        ORDER BY effective_from DESC
                        LIMIT 1
                        """,
                        tenant_id,
                    )
                    if revision == self._policy_revision(current):
                        return candidate
                row = await conn.fetchrow(
                    """
                    SELECT *
                    FROM tenant_call_limits
                    WHERE tenant_id = $1 AND is_active = TRUE
                    ORDER BY effective_from DESC
                    LIMIT 1
                    """,
                    tenant_id,
                )
        except asyncpg.PostgresError as e:
            # Permissive defaults only when the table/column is not there yet.
            # Any other error (dropped connection, recovery mode, ...) used to
            # fall through to the same defaults, silently dropping the tenant's
            # blocked countries, spend cap and business hours for that call.
            # Re-raise: evaluate() turns it into a BLOCK the dialer defers.
            if not _is_missing_schema_error(e):
                raise
            logger.debug(f"tenant_call_limits query failed (table may not exist): {e}")
            return TenantCallLimits()

        if not row:
            # No explicit limits for this tenant. Every default applies, except
            # that the number of simultaneous calls is the one sold with the
            # tenant's plan (3 on Basic, 10 on Business). Without this, every
            # self-serve tenant was allowed the default of 10.
            limits = TenantCallLimits()
            plan_concurrency = await self._plan_concurrent_calls(tenant_id)
            if plan_concurrency is not None:
                limits.max_concurrent_calls = plan_concurrency
            return limits

        limits = TenantCallLimits(
            calls_per_minute=row["calls_per_minute"],
            calls_per_hour=row["calls_per_hour"],
            calls_per_day=row["calls_per_day"],
            max_concurrent_calls=row["max_concurrent_calls"],
            max_queue_size=row["max_queue_size"],
            monthly_minutes_allocated=row["monthly_minutes_allocated"],
            monthly_minutes_used=row["monthly_minutes_used"],
            # asyncpg returns NUMERIC columns as decimal.Decimal, but every
            # downstream consumer (spend-cap arithmetic, the JSON limits
            # cache) works in plain float. Coerce once, here at the DB
            # boundary, so Decimal never leaks into `Decimal + float`
            # arithmetic (raises TypeError) or `json.dumps` (raises
            # TypeError, silently swallowed by the cache try/except below).
            monthly_spend_cap=(
                float(row["monthly_spend_cap"]) if row["monthly_spend_cap"] is not None else None
            ),
            monthly_spend_used=(
                float(row["monthly_spend_used"]) if row["monthly_spend_used"] is not None else 0.0
            ),
            max_call_duration_seconds=row["max_call_duration_seconds"],
            min_call_interval_seconds=row["min_call_interval_seconds"],
            allowed_country_codes=row["allowed_country_codes"] or [],
            blocked_country_codes=row["blocked_country_codes"] or [],
            blocked_prefixes=row["blocked_prefixes"] or [],
            features_enabled=row["features_enabled"] or {},
            features_disabled=row["features_disabled"] or {},
            respect_business_hours=row["respect_business_hours"],
            business_hours_timezone=row["business_hours_timezone"],
            is_active=row["is_active"],
        )

        # Parse time fields
        if row["business_hours_start"]:
            limits.business_hours_start = row["business_hours_start"]
        if row["business_hours_end"]:
            limits.business_hours_end = row["business_hours_end"]

        # Cache for 60 seconds
        if self._redis:
            try:
                await self._redis.setex(
                    cache_key,
                    60,
                    json.dumps(
                        {
                            "policy_revision": self._policy_revision(row),
                            "calls_per_minute": limits.calls_per_minute,
                            "calls_per_hour": limits.calls_per_hour,
                            "calls_per_day": limits.calls_per_day,
                            "max_concurrent_calls": limits.max_concurrent_calls,
                            "max_queue_size": limits.max_queue_size,
                            "monthly_minutes_allocated": limits.monthly_minutes_allocated,
                            "monthly_minutes_used": limits.monthly_minutes_used,
                            "monthly_spend_cap": limits.monthly_spend_cap,
                            "monthly_spend_used": limits.monthly_spend_used,
                            "max_call_duration_seconds": limits.max_call_duration_seconds,
                            "min_call_interval_seconds": limits.min_call_interval_seconds,
                            "allowed_country_codes": limits.allowed_country_codes,
                            "blocked_country_codes": limits.blocked_country_codes,
                            "blocked_prefixes": limits.blocked_prefixes,
                            "features_enabled": limits.features_enabled,
                            "features_disabled": limits.features_disabled,
                            "respect_business_hours": limits.respect_business_hours,
                            "business_hours_start": (
                                limits.business_hours_start.isoformat()
                                if limits.business_hours_start else None
                            ),
                            "business_hours_end": (
                                limits.business_hours_end.isoformat()
                                if limits.business_hours_end else None
                            ),
                            "business_hours_timezone": limits.business_hours_timezone,
                            "is_active": limits.is_active,
                        }
                    ),
                )
            except Exception:
                pass

        return limits

    async def _get_partner_limits(self, tenant_id: str) -> Optional[PartnerLimits]:
        """Fetch partner limits if tenant has a partner."""
        partner_id = await self._get_partner_id(tenant_id)
        if not partner_id:
            return None

        cache_key = f"callguard:limits:partner:{partner_id}"

        # Try cache first
        if self._redis:
            try:
                cached = await self._redis.get(cache_key)
                if cached:
                    data = json.loads(cached)
                    return PartnerLimits(**data)
            except Exception:
                pass

        # Fetch from database
        try:
            async with self._db_pool.acquire() as conn:
                row = await conn.fetchrow(
                    """
                    SELECT *
                    FROM partner_limits
                    WHERE partner_id = $1 AND is_active = TRUE
                    """,
                    partner_id,
                )
        except asyncpg.PostgresError as e:
            # Same rule as _get_tenant_limits: only a missing table means "no
            # partner limits"; any other error must not drop the partner caps.
            if not _is_missing_schema_error(e):
                raise
            logger.debug(f"partner_limits query failed (table may not exist): {e}")
            return None

        if not row:
            # Nothing saved: the standard limits, as the staff panel shows.
            return PartnerLimits()

        limits = PartnerLimits(
            max_tenants=row["max_tenants"],
            current_tenant_count=row["current_tenant_count"],
            aggregate_calls_per_minute=row["aggregate_calls_per_minute"],
            aggregate_calls_per_hour=row["aggregate_calls_per_hour"],
            aggregate_calls_per_day=row["aggregate_calls_per_day"],
            aggregate_concurrent_calls=row["aggregate_concurrent_calls"],
            # Same Decimal-from-NUMERIC boundary issue as monthly_spend_*
            # above: coerce here so the JSON cache write below never raises.
            revenue_share_percent=(
                float(row["revenue_share_percent"])
                if row["revenue_share_percent"] is not None
                else None
            ),
            min_billing_amount=(
                float(row["min_billing_amount"]) if row["min_billing_amount"] is not None else None
            ),
            max_billing_amount=(
                float(row["max_billing_amount"]) if row["max_billing_amount"] is not None else None
            ),
            feature_whitelist=row["feature_whitelist"] or [],
            feature_blacklist=row["feature_blacklist"] or [],
            fraud_detection_sensitivity=row["fraud_detection_sensitivity"],
            is_active=row["is_active"],
        )

        # Cache for 60 seconds
        if self._redis:
            try:
                await self._redis.setex(
                    cache_key,
                    60,
                    json.dumps(
                        {
                            "max_tenants": limits.max_tenants,
                            "current_tenant_count": limits.current_tenant_count,
                            "aggregate_calls_per_minute": limits.aggregate_calls_per_minute,
                            "aggregate_calls_per_hour": limits.aggregate_calls_per_hour,
                            "aggregate_calls_per_day": limits.aggregate_calls_per_day,
                            "aggregate_concurrent_calls": limits.aggregate_concurrent_calls,
                            "revenue_share_percent": limits.revenue_share_percent,
                            "min_billing_amount": limits.min_billing_amount,
                            "max_billing_amount": limits.max_billing_amount,
                            "feature_whitelist": limits.feature_whitelist,
                            "feature_blacklist": limits.feature_blacklist,
                            "fraud_detection_sensitivity": limits.fraud_detection_sensitivity,
                            "is_active": limits.is_active,
                        }
                    ),
                )
            except Exception:
                pass

        return limits

    async def _get_partner_id(self, tenant_id: str) -> Optional[str]:
        """The partner's own workspace id for a tenant, or None.

        The product links a workspace through ``white_label_partner_id``;
        ``tenants.partner_id`` is the older link, used when that one is empty or
        the schema does not have it.
        """
        # The partner record belongs to another tenant than the caller.
        try:
            async with acquire_with_tenant(self._db_pool, None) as conn:
                row = await conn.fetchrow(
                    """
                    SELECT COALESCE(w.tenant_id, t.partner_id) AS partner_id
                    FROM tenants t
                    LEFT JOIN white_label_partners w ON w.id = t.white_label_partner_id
                    WHERE t.id = $1
                    """,
                    tenant_id,
                )
                return str(row["partner_id"]) if row and row.get("partner_id") else None
        except asyncpg.PostgresError as e:
            # Only missing schema falls through. Any other error must not read
            # as "no partner": that would let _check_partner_active pass a
            # suspended partner's tenant.
            if not _is_missing_schema_error(e):
                raise
            logger.debug(f"white-label partner lookup failed (schema missing): {e}")
        try:
            async with acquire_with_tenant(self._db_pool, None) as conn:
                row = await conn.fetchrow("SELECT partner_id FROM tenants WHERE id = $1", tenant_id)
                return str(row["partner_id"]) if row and row.get("partner_id") else None
        except asyncpg.PostgresError as e:
            if not _is_missing_schema_error(e):
                raise
            logger.debug(f"partner_id lookup failed (column may not exist): {e}")
        return None

    async def _get_queue_position(self, tenant_id: str) -> int:
        """Get queue position for tenant."""
        # Simplified - in production, implement proper queue
        if self._redis:
            try:
                key = f"callguard:queue:{tenant_id}"
                position = await self._redis.incr(key)
                await self._redis.expire(key, 300)
                return int(position)
            except Exception:
                pass
        return 0

    def _get_retry_after_seconds(self, check_results: List[CheckResult]) -> int:
        """The wait the failed check worked out, else 60."""
        return check_results[-1].details.get("retry_after_seconds") or 60

    async def _log_decision(
        self,
        result: GuardResult,
        partner_id: Optional[str] = None,
    ) -> None:
        """Log guard decision to database."""
        try:
            async with acquire_with_tenant(
                self._db_pool, str(result.tenant_id)
            ) as conn:
                await conn.execute(
                    """
                    INSERT INTO call_guard_decisions (
                        tenant_id,
                        partner_id,
                        call_id,
                        phone_number,
                        decision,
                        checks_performed,
                        failed_checks,
                        queue_position,
                        retry_after_seconds,
                        total_latency_ms
                    ) VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
                    """,
                    result.tenant_id,
                    partner_id,
                    result.call_id,
                    result.phone_number,
                    result.decision.value,
                    # Raw list — the pool's jsonb codec (app.core.db) encodes
                    # via json.dumps on write; a pre-dumped string here would
                    # be double-encoded into a JSON string scalar.
                    [r.to_dict() for r in result.check_results],
                    [c.value for c in result.failed_checks],
                    result.queue_position,
                    result.retry_after_seconds,
                    result.total_latency_ms,
                )
        except asyncpg.PostgresError as e:
            logger.debug(f"call_guard_decisions insert failed (table may not exist): {e}")
