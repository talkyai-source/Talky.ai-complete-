#!/usr/bin/env python3
"""Validate a single lock transfer and the separate live traffic observation."""
from __future__ import annotations

import argparse
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import re
import sys

COUNTERS = {"gateway_sessions", "asterisk_legs", "redis_leases", "db_live_calls"}


class Refused(ValueError):
    pass


def require(test):
    if not test:
        raise Refused("role step requirements not met")


def when(value):
    stamp = datetime.fromisoformat(value.replace("Z", "+00:00"))
    require(stamp.utcoffset() == timedelta(0))
    return stamp


def validate_move(doc, commit, owner, peer, now):
    require(re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit))
    require(doc["kind"] == "phone_owner_transfer" and doc["candidate"] == commit)
    require(doc["from"] == owner and doc["to"] == peer and owner != peer)
    require(doc["inbound_frozen"] is True and doc["outbound_frozen"] is True)
    require(re.fullmatch(r"[0-9a-f]{32}", doc["nonce"]))
    approved = when(doc["approved_at"])
    expires = when(doc["expires_at"])
    require(approved <= now < expires <= approved + timedelta(minutes=15))


def consume_move(doc, directory):
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / doc["nonce"]).open("x", encoding="ascii") as used:
        used.write(doc["candidate"] + "\n")


def validate_observation(doc, now, approved_at):
    require(doc["kind"] == "read_only_non_atomic_observation")
    require(doc["complete"] is True and doc["all_zero_observed"] is True)
    start, finish = when(doc["started_at"]), when(doc["finished_at"])
    require(max(now - timedelta(seconds=45), approved_at) <= start <= finish <= now)
    require(set(doc["observations"]) == COUNTERS)
    for item in doc["observations"].values():
        require(item["error"] is None and type(item["count"]) is int and item["count"] == 0)
        require(start <= when(item["started_at"]) <= when(item["finished_at"]) <= finish)


def validate_standby(doc, node, owner):
    require(doc["node"] == node and doc["holder"] == owner and node != owner)
    require(doc["owner"] is False and doc["telephony_enabled"] is True)
    require(type(doc["sessions"]) is int and doc["sessions"] == 0)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--approval", required=True, type=Path)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--owner", required=True)
    parser.add_argument("--peer", required=True)
    parser.add_argument("--observe", action="store_true", help="also validate fresh JSON from stdin")
    parser.add_argument("--consume", type=Path, help="store the single-use nonce after observation")
    args = parser.parse_args()
    try:
        doc = json.loads(args.approval.read_bytes())
        # The observer is the other end of a pipe. Check freshness and
        # approval expiry only after its final byte has arrived.
        observation = json.load(sys.stdin) if args.observe else None
        now = datetime.now(timezone.utc)
        validate_move(doc, args.candidate, args.owner, args.peer, now)
        if args.observe:
            validate_observation(observation, now, when(doc["approved_at"]))
        if args.consume:
            require(args.observe)
            consume_move(doc, args.consume)
        return 0
    except (ValueError, OSError, TypeError, AttributeError, KeyError):
        print("unconfirmed traffic freeze, ownership or live counts", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
