"""Authenticate AppSumo v2 deliveries before interpreting any JSON.

https://docs.licensing.appsumo.com/webhook/webhook__security.html
The timestamp in the signature identifies a delivery. Only created_at orders changes.
"""
from __future__ import annotations

import hmac
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from .licenses import Change, DealError, fingerprint

MAX_BYTES = 64 * 1024
SKEW_MS = 300_000
_EVENTS = frozenset({"purchase", "activate", "deactivate", "upgrade", "downgrade", "migrate", "renewed", "past_due"})


class BadSignature(DealError):
    def __init__(self):
        super().__init__("invalid_signature")


def looks_signed(timestamps: list[str], signatures: list[str]) -> bool:
    return (len(timestamps) == 1 and len(signatures) == 1
            and bool(re.fullmatch(r"[0-9]{13}", timestamps[0]))
            and bool(re.fullmatch(r"[0-9a-f]{64}", signatures[0])))


def authenticate(raw: bytes, timestamps: list[str], signatures: list[str], signing_material: str) -> None:
    if not signing_material.strip() or not looks_signed(timestamps, signatures):
        raise BadSignature()
    stamp = timestamps[0]
    expected = hmac.digest(signing_material.encode("utf-8"), stamp.encode("ascii") + raw, "sha256").hex()
    if not hmac.compare_digest(expected, signatures[0]) or abs(time.time_ns() // 1_000_000 - int(stamp)) > SKEW_MS:
        raise BadSignature()


def _strict_pairs(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Repeated field")
    return result


def _reject_constant(_):
    raise ValueError("Invalid numeric value")


def json_object(raw: bytes) -> dict[str, Any]:
    try:
        value = json.loads(raw.decode("utf-8"), object_pairs_hook=_strict_pairs, parse_constant=_reject_constant)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise DealError("invalid_payload")


def key_digest(value: object) -> bytes:
    if not isinstance(value, str) or len(value) != 36:
        raise DealError("invalid_reference")
    try:
        identifier = UUID(value)
    except ValueError:
        raise DealError("invalid_reference") from None
    if not identifier.int or str(identifier) != value.lower():
        raise DealError("invalid_reference")
    return fingerprint(str(identifier))


@dataclass(frozen=True, slots=True)
class Delivery:
    event: str
    change: Change | None


def parse_delivery(raw: bytes, product_id: int) -> Delivery:
    """Test events have no commercial terms. Never project them onto a real account."""
    payload = json_object(raw)
    event = payload.get("event")
    if not isinstance(event, str) or event not in _EVENTS:
        raise DealError("unsupported_event")
    if "product_id" in payload and (type(payload["product_id"]) is not int or payload["product_id"] != product_id):
        raise DealError("wrong_product")
    if "test" in payload:
        if payload["test"] is not True:
            raise DealError("invalid_payload")
        return Delivery(event, None)
    # The supported offer is a stand-alone lifetime deal. No inferred add-on or renewal benefits.
    if ("subscription" in payload or "parent_license_key" in payload
            or event in {"migrate", "renewed", "past_due"}
            or type(payload.get("unit_quantity", 1)) is not int or payload.get("unit_quantity", 1) != 1):
        raise DealError("unsupported_offer")
    ms = payload.get("created_at")
    if type(ms) is not int or not 0 < ms <= time.time_ns() // 1_000_000 + SKEW_MS:
        raise DealError("invalid_payload")
    name = payload.get("partner_plan_name")
    if name is not None and (not isinstance(name, str) or not 1 <= len(name) <= 150 or not name.isprintable()):
        raise DealError("invalid_payload")
    current_ref = key_digest(payload.get("license_key"))
    previous = key_digest(payload["prev_license_key"]) if "prev_license_key" in payload else None
    if previous == current_ref:
        raise DealError("unsupported_offer")
    extra = payload.get("extra")
    refunded = event == "deactivate" and isinstance(extra, dict) and extra.get("reason") == "Refunded by customer"
    return Delivery(event, Change(
        kind=event, fingerprint=current_ref, event_ms=ms, previous=previous,
        purchased_at=datetime(1970, 1, 1, tzinfo=UTC) + timedelta(milliseconds=ms),
        tier=payload.get("tier"), partner_plan_name=name, refund=refunded,
    ))
