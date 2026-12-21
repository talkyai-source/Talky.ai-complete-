#!/usr/bin/env python3
"""Emit only process, schema and lease facts needed by the APP controller."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from urllib.error import HTTPError
from urllib.request import build_opener, ProxyHandler, HTTPRedirectHandler

sys.path.insert(0, str(Path(__file__).resolve().parent))
from phone_lock_holder import current
from verify_role_step import require

ROOT = Path(__file__).resolve().parents[3]


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def fetch(port, path, statuses=(200,)):
    opener = build_opener(ProxyHandler({}), NoRedirect)
    try:
        response = opener.open(f"http://127.0.0.1:{port}{path}", timeout=4)
    except HTTPError as error:
        if error.code not in statuses:
            raise
        response = error
    with response:
        require(response.status in statuses)
        return response.status, json.loads(response.read(65537))


def sessions():
    count = fetch(18080, "/stats")[1]["active_sessions"]
    require(type(count) is int and count >= 0)
    return count


def observe(node, file):
    before = current(file)
    code, data = fetch(8000, "/api/v1/healthz/owner", (200, 503))
    count = sessions()
    require(current(file) == before)
    require(data["telephony_enabled"] is True and data["owner"] is (code == 200))
    require((before == node) is data["owner"])
    return dict(node=node, holder=before, owner=data["owner"], connected=data["call_control_connected"],
                telephony_enabled=True, sessions=count)


async def heads(file):
    import asyncpg
    from dotenv import dotenv_values

    values = dotenv_values(file, interpolate=False)
    conn = await asyncpg.connect(values["DATABASE_URL"], timeout=5, command_timeout=5)
    try:
        return {row["version_num"] for row in await conn.fetch("SELECT version_num FROM public.alembic_version")}
    finally:
        await conn.close()


def plan(file, candidate, stage):
    from alembic.config import Config
    from alembic.script import ScriptDirectory

    config = Config()
    config.set_main_option("script_location", str(stage / "backend" / "Alembic"))
    history = ScriptDirectory.from_config(config)
    expected = set(history.get_heads())
    actual = asyncio.run(heads(file))
    require(actual and expected and actual <= {item.revision for item in history.walk_revisions()})
    old = subprocess.check_output(["git", "-C", str(ROOT), "rev-parse", "HEAD"], text=True).strip()
    return {"candidate": candidate, "old": old, "migration": expected != actual}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["status", "confirm-owner", "idle", "prepare", "migrated"])
    parser.add_argument("--node", required=True)
    parser.add_argument("--env-file", type=Path, required=True)
    parser.add_argument("--stage", type=Path)
    parser.add_argument("--candidate")
    args = parser.parse_args()
    try:
        if args.mode in {"prepare", "migrated"}:
            result = plan(args.env_file, args.candidate, args.stage)
            if args.mode == "migrated":
                require(not result["migration"])
            else:
                print(json.dumps(result))
        elif args.mode == "idle":
            require(sessions() == 0)
        else:
            observed = observe(args.node, args.env_file)
            if args.mode == "confirm-owner":
                require(observed["owner"] is True and observed["connected"] is True)
                print(args.node)
            else:
                print(json.dumps(observed))
    except Exception as exc:
        print(f"unverified application state ({type(exc).__name__})", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
