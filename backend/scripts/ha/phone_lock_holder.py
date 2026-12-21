#!/usr/bin/env python3
"""Read the live call lease without modifying it or exposing its value."""
from __future__ import annotations

import argparse
from pathlib import Path
import re
import sys


def holder(value, ttl_ms):
    if type(ttl_ms) is not int or ttl_ms <= 0 or not isinstance(value, str):
        raise ValueError("missing or expired phone owner")
    match = re.fullmatch(r"([a-zA-Z0-9][a-zA-Z0-9._-]{0,252}):[a-f0-9]{8}", value)
    if not match:
        raise ValueError("invalid phone owner")
    return match[1]


def current(env_file):
    from dotenv import dotenv_values
    from redis import Redis

    with Path(env_file).open(encoding="utf-8") as stream:
        settings = dotenv_values(stream=stream, interpolate=False)
    with Redis.from_url(settings["REDIS_URL"], decode_responses=True, socket_connect_timeout=3,
                        socket_timeout=3) as client:
        with client.pipeline(transaction=True) as pipe:
            pipe.get("telephony:ari_owner")
            pipe.pttl("telephony:ari_owner")
            return holder(*pipe.execute())


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True)
    args = parser.parse_args()
    try:
        print(current(args.env_file))
    except Exception:
        print("live phone ownership could not be verified", file=sys.stderr)
        raise SystemExit(1)
