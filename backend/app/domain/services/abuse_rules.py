"""Staff-written fraud rules, checked when an outbound call is about to start.

A rule acts when the count of earlier matching calls has reached its threshold:
with a block threshold of 5, five calls go through and the next is stopped.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
from functools import lru_cache
from typing import Any, Dict, List, Optional
from uuid import UUID

from app.core.db_utils import acquire_with_tenant
from app.domain.services import abuse_observer
from app.domain.services.abuse_detection import HIGH_RISK_COUNTRIES
from app.domain.services.call_status import TERMINAL_CALL_STATUSES
from app.domain.services.phone_number_normalizer import (
    is_strict_e164,
    normalize_suppression_key,
    region_of_e164,
    validate_country,
)

logger = logging.getLogger(__name__)

# action_details->>'source' of the events written here. CallGuard must not read
# them back as "recent abuse": the rule decides again at every call.
RULE_SOURCE = "abuse_rule"

SUPPORTED_RULE_TYPES = (
    "velocity_spike",
    "repeat_number",
    "sequential_dialing",
    "toll_fraud",
    "international_spike",
    "short_duration_pattern",
    "wangiri",
)
SUPPORTED_ACTIONS = ("flag", "warn", "throttle", "block")
MAX_WINDOW_MINUTES = 1440

_UNSUPPORTED_TYPES = {
    "premium_rate": "Premium-rate numbers are always blocked",
    "after_hours": "Use calling hours in the call limits",
}
_DEFAULT_SHORT_SECONDS = 10
_WANGIRI_SECONDS = 5

_ignored: set = set()  # (rule id, problem) already logged
_writes: set = set()  # event writes still running


def parameter_error(rule_type: str, parameters: Any) -> Optional[str]:
    if not isinstance(parameters, dict):
        return "The rule settings must be a list of names and values"
    if rule_type == "short_duration_pattern" and "max_seconds" in parameters:
        value = parameters["max_seconds"]
        if type(value) is not int or value < 1:
            return "max_seconds must be a whole number of 1 or more"
    if rule_type == "toll_fraud" and "countries" in parameters:
        value = parameters["countries"]
        try:
            if not isinstance(value, list) or not value:
                raise ValueError
            for country in value:
                validate_country(country)
        except (ValueError, TypeError):
            return "countries must be a list of two-letter country codes, such as PK"
    return None


def rule_error(
    rule_type: str, action: str, warn: Optional[int], block: Optional[int],
    window: Optional[int], parameters: Any,
) -> Optional[str]:
    """Why a rule cannot be enforced, as a sentence for staff, or None."""
    if rule_type not in SUPPORTED_RULE_TYPES:
        return _UNSUPPORTED_TYPES.get(rule_type, "This type cannot be checked")
    if action == "suspend":
        return "Automatic suspension is not available. Choose block"
    if action not in SUPPORTED_ACTIONS:
        return "Unknown action"
    if any(t is not None and t < 1 for t in (warn, block)):
        return "Thresholds must be 1 or more"
    if action in ("block", "throttle") and block is None:
        return "Set a block threshold for this action"
    if action in ("flag", "warn") and warn is None and block is None:
        return "Set a warn threshold or a block threshold"
    if warn is not None and block is not None and warn > block:
        return "The warn threshold cannot be higher than the block threshold"
    if window is not None and not 1 <= window <= MAX_WINDOW_MINUTES:
        return "The window must be between 1 and 1440 minutes"
    return parameter_error(rule_type, parameters)


def _usable(row) -> Optional[Dict[str, Any]]:
    """The rule ready to evaluate, or None (logged once) if it cannot be."""
    rule = dict(row)
    parameters = rule.get("parameters")
    if isinstance(parameters, str):
        try:
            parameters = json.loads(parameters)
        except ValueError:
            pass
    rule["parameters"] = parameters if parameters is not None else {}
    window = rule.get("analysis_window_minutes")
    window = 60 if window is None else window
    warn, block = rule.get("warn_threshold"), rule.get("block_threshold")
    problem = None
    if rule["rule_type"] not in SUPPORTED_RULE_TYPES or rule["action_on_trigger"] not in SUPPORTED_ACTIONS:
        problem = "unsupported type or action"
    elif any(t is not None and t < 1 for t in (warn, block)) or window < 1:
        problem = "threshold or window below 1"
    else:
        problem = parameter_error(rule["rule_type"], rule["parameters"])
    if problem:
        key = (str(rule["id"]), problem)
        if key not in _ignored:
            _ignored.add(key)
            logger.warning("abuse_rule_ignored rule=%s reason=%s", rule["id"], problem)
        return None
    # An older, longer window is shortened rather than switched off.
    rule["window_seconds"] = min(window, MAX_WINDOW_MINUTES) * 60
    return rule


@lru_cache(maxsize=20000)
def _canonical(number: str) -> str:
    """One spelling per number, whatever form the calls row holds."""
    if is_strict_e164(number):
        return number
    return normalize_suppression_key(number) or number


@lru_cache(maxsize=20000)
def _country(number: str) -> Optional[str]:
    return region_of_e164(number)


def _until(window: int, age: float) -> int:
    return max(1, math.ceil(window - age))


def _count(rule: Dict[str, Any], number: str, calls: List[dict]):
    """(count, seconds until it can fall below the block threshold), or None
    when the rule does not concern this destination.

    ``calls`` are earlier calls, newest first, each with ``age`` in seconds.
    """
    kind, window = rule["rule_type"], rule["window_seconds"]
    block = rule.get("block_threshold")
    calls = [c for c in calls if c["age"] < window]

    if kind == "sequential_dialing":
        by_number: Dict[int, float] = {}
        for call in calls:
            digits = call["number"].lstrip("+")
            if digits.isdigit():
                by_number[int(digits)] = max(call["age"], by_number.get(int(digits), 0))
        here = int(number.lstrip("+"))
        run = [here]
        for step in (-1, 1):
            n = here + step
            while n in by_number:
                run.append(n)
                n += step
        earlier = run[1:]  # the numbers next to this one, not this one
        oldest = max((by_number[n] for n in earlier), default=0)
        return len(earlier), _until(window, oldest)

    if kind == "international_spike":
        here = _country(number)
        others: Dict[str, float] = {}
        for call in calls:
            country = _country(call["number"])
            if country and country != here:
                others.setdefault(country, call["age"])  # newest call of each
        ages = sorted(others.values())  # newest first
        age = ages[block - 1] if block and len(ages) >= block else 0
        return len(others), _until(window, age)

    if kind == "velocity_spike":
        matching = calls
    elif kind == "repeat_number":
        matching = [c for c in calls if c["number"] == number]
    elif kind == "toll_fraud":
        risky = {c.upper() for c in rule["parameters"].get("countries", HIGH_RISK_COUNTRIES)}
        if _country(number) not in risky:
            return None
        matching = [c for c in calls if _country(c["number"]) in risky]
    elif kind == "short_duration_pattern":
        limit = rule["parameters"].get("max_seconds", _DEFAULT_SHORT_SECONDS)
        # An unanswered call has no length and says nothing about its content.
        matching = [c for c in calls if c["finished"] and 0 < c["duration"] < limit]
    else:  # wangiri
        matching = [
            c for c in calls
            if c["finished"] and c["number"] == number and c["duration"] < _WANGIRI_SECONDS
        ]
    age = matching[block - 1]["age"] if block and len(matching) >= block else 0
    return len(matching), _until(window, age)


async def check_abuse_rules(
    pool, redis, *, tenant_id: str, phone_number: str, call_id: Optional[str]
) -> Optional[Dict[str, Any]]:
    """What stops this call ({"action", "rule_type", ...}), or None.

    Database errors are raised: the caller decides to fail closed.
    """
    # Global rules have no tenant, so tenant-scoped row security would hide them.
    async with acquire_with_tenant(pool, None) as conn:
        rows = await conn.fetch(
            """
            SELECT id, tenant_id, rule_name, rule_type, parameters, warn_threshold,
                   block_threshold, action_on_trigger, analysis_window_minutes
              FROM abuse_detection_rules
             WHERE is_active AND (tenant_id = $1 OR tenant_id IS NULL)
             ORDER BY priority ASC NULLS LAST, created_at ASC
            """,
            str(tenant_id),
        )
    if not rows:
        return None
    rules = [rule for rule in (_usable(r) for r in rows) if rule]
    own = {r["rule_type"] for r in rules if r["tenant_id"] is not None}
    rules = [r for r in rules if r["tenant_id"] is not None or r["rule_type"] not in own]
    if not rules:
        return None

    call_id = str(call_id) if call_id else None
    async with acquire_with_tenant(pool, str(tenant_id)) as conn:
        history = await conn.fetch(
            """
            SELECT phone_number, duration_seconds,
                   (ended_at IS NOT NULL OR status = ANY($4::text[])) AS finished,
                   EXTRACT(EPOCH FROM (NOW() - created_at))::float8 AS age
              FROM calls
             WHERE tenant_id = $1 AND direction = 'outbound' AND NOT is_test
               AND created_at > NOW() - make_interval(secs => $2)
               AND ($3::text IS NULL OR (id::text <> $3 AND talklee_call_id IS DISTINCT FROM $3))
             ORDER BY created_at DESC
            """,
            str(tenant_id),
            max(r["window_seconds"] for r in rules),
            call_id,
            list(TERMINAL_CALL_STATUSES),
        )
    calls = [
        {
            "number": _canonical(r["phone_number"]),
            "age": r["age"],
            "finished": r["finished"],
            "duration": r["duration_seconds"] or 0,
        }
        for r in history
    ]

    stop: Optional[Dict[str, Any]] = None
    for rule in rules:
        counted = _count(rule, phone_number, calls)
        if counted is None:
            continue
        count, wait = counted
        warn, block = rule.get("warn_threshold"), rule.get("block_threshold")
        action = rule["action_on_trigger"]
        over = block is not None and count >= block
        if over and action in ("block", "throttle"):
            taken = "blocked" if action == "block" else "throttled"
            found = {
                "action": action, "rule_type": rule["rule_type"], "rule_id": str(rule["id"]),
                "count": count, "threshold": block, "retry_after_seconds": wait,
            }
            # A block outranks a wait; of two waits the longer one holds.
            if (
                stop is None
                or (action == "block" and stop["action"] != "block")
                or (action == stop["action"] == "throttle" and wait > stop["retry_after_seconds"])
            ):
                stop = found
            threshold = block
        elif over and action in ("flag", "warn"):
            taken, threshold = ("flagged" if action == "flag" else "warned"), block
        elif warn is not None and count >= warn:
            taken, threshold = ("flagged" if action == "flag" else "warned"), warn
        else:
            continue
        # In the background: recording must never delay or change the decision.
        task = asyncio.create_task(_record(
            pool, redis, str(tenant_id), rule, phone_number, call_id, taken, count, threshold
        ))
        _writes.add(task)
        task.add_done_callback(_writes.discard)
    return stop


async def _claim(redis, key: str) -> bool:
    """One event per workspace, rule and destination per hour."""
    if redis is not None:
        try:
            return bool(await redis.set(key, "1", nx=True, ex=abuse_observer.DEDUP_SECONDS))
        except Exception as exc:  # noqa: BLE001 - fall back to this process
            logger.warning("abuse_rule_dedup_redis_error error=%s", type(exc).__name__)
    return abuse_observer._local_claim(key)


async def _record(
    pool, redis, tenant_id, rule, phone_number, call_id, taken, count, threshold
) -> None:
    try:
        if not await _claim(redis, f"abuse:rule:{tenant_id}:{rule['id']}:{phone_number}"):
            return
        try:
            call_uuid = UUID(call_id) if call_id else None
        except ValueError:
            call_uuid = None  # a talklee id has no place in a uuid column
        async with acquire_with_tenant(pool, tenant_id) as conn:
            await conn.execute(
                """
                INSERT INTO abuse_events (
                    tenant_id, event_type, severity, trigger_value, threshold_value,
                    phone_number_called, call_id, action_taken, action_details
                )
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                """,
                tenant_id,
                rule["rule_type"],
                "high" if taken in ("blocked", "throttled") else "medium",
                count,
                threshold,
                phone_number,
                call_uuid,
                taken,
                json.dumps({
                    "source": RULE_SOURCE,
                    "rule_id": str(rule["id"]),
                    "rule_name": rule["rule_name"],
                    "count": count,
                    "threshold": threshold,
                }),
            )
    except Exception as exc:  # noqa: BLE001 - recording must never surface
        logger.error("abuse_rule_event_not_recorded rule=%s error=%s", rule["id"], type(exc).__name__)


async def drain_event_writes() -> None:
    """Wait for event writes still running."""
    while _writes:
        await asyncio.gather(*list(_writes), return_exceptions=True)
