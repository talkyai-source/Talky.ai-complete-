#!/usr/bin/env python3
"""Evidence from a dedicated test line and the private two-server lab."""
from __future__ import annotations

import argparse
import asyncio
from contextlib import AsyncExitStack
from datetime import datetime, timezone
import hashlib
from ipaddress import IPv4Address
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import uuid

LAB_APP = "talky_lab_echo"


def check(condition):
    if not condition:
        raise ValueError("lab condition not met")


def address(value):
    ip = IPv4Address(value)
    check(ip.is_private and not ip.is_multicast and not ip.is_loopback and not ip.is_link_local
          and not ip.is_unspecified and not ip.is_reserved)
    return str(ip)


def document_calls(registrations, aor, evidence, now):
    active = [row for row in registrations if row["enabled"] == "yes"]
    check(len(active) == 1 and active[0]["AOR"] == aor and active[0]["state"] == "REGISTERED_STATE")
    check(evidence["spare_line_only"] is True and evidence["aor"] == aor and aor.startswith("sip:"))
    calls = evidence["calls"]
    check(len(calls) == 2 and {c["direction"] for c in calls} == {"inbound", "outbound"})
    check(len({c["call_digest"] for c in calls}) == 2)
    for call in calls:
        check(re.fullmatch(r"[a-f0-9]{64}", call["call_digest"]))
        elapsed = (now - datetime.fromisoformat(call["ended_utc"].replace("Z", "+00:00"))).total_seconds()
        check(0 <= elapsed <= 1800)
        check(call["answered"] is True and call["via_edge"] is True)
        check(call["heard_at_origin"] is True and call["heard_at_destination"] is True)


def session_spec(identity, listen, port, source, remote_port):
    check(address(listen) != address(source))
    check(1024 <= port <= 65535 and 1024 <= remote_port <= 65535)
    payload = dict(session_id=identity, listen_ip=listen, listen_port=port, remote_ip=source,
                   remote_port=remote_port, codec="pcmu", ptime_ms=20, echo_enabled=True)
    payload["config_digest"] = hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()
    return payload


def flowing(stats, spec):
    check(stats["session_id"] == spec["session_id"] and stats["config_digest"] == spec["config_digest"])
    return all(type(stats[name]) is int and stats[name] >= 50 for name in ("packets_in", "packets_out"))


class Lab:
    def __init__(self, client):
        import aiohttp

        host = address(os.environ["ASTERISK_ARI_HOST"])
        self.base = f"http://{host}:8088/ari"
        self.client = client
        self.login = aiohttp.BasicAuth(os.environ["ASTERISK_ARI_USER"], os.environ["ASTERISK_ARI_PASSWORD"])

    async def request(self, method, path, *, gateway=False, data=None, params=None, cleanup=False):
        base = "http://127.0.0.1:18080" if gateway else self.base
        headers = {"Authorization": "Bearer " + os.environ["VOICE_GATEWAY_AUTH_TOKEN"]} if gateway else {}
        async with self.client.request(method, base + path, params=params, json=data, headers=headers,
                                       auth=None if gateway else self.login, allow_redirects=False) as response:
            if cleanup and response.status == 404:
                return {}
            check(response.status in {200, 201, 204})
            return await response.json() if response.status != 204 else {}

    async def connected_peer(self):
        info = await self.request("GET", "/asterisk/info")
        identity = info["system"]["entity_id"]
        check(isinstance(identity, str) and identity.strip())
        app = os.environ["ASTERISK_ARI_APP"]
        check(re.fullmatch(r"[A-Za-z0-9_-]+", app) and app != LAB_APP)
        check((await self.request("GET", "/applications/" + app))["name"] == app)
        async with self.client.get("http://127.0.0.1:8000/api/v1/healthz/owner", allow_redirects=False) as response:
            check(response.status == 200)
            control = await response.json()
            check(control["owner"] is True and control["call_control_connected"] is True)
        return identity

    async def move(self):
        before = await self.connected_peer()
        print("Baseline confirmed. Waiting for the operator to move the lab address.", file=sys.stderr, flush=True)
        while True:
            await asyncio.sleep(2)
            try:
                after = await self.connected_peer()
                if after != before:
                    await asyncio.sleep(2)
                    if await self.connected_peer() == after:
                        return {"peer_changed": True, "call_control_connected": True}
            except (ValueError, KeyError, OSError, TimeoutError):
                continue

    async def echo(self, port):
        listen = address(os.environ["ASTERISK_GATEWAY_RTP_IP"])
        expected = address(os.environ["TALKY_LAB_RTP_SOURCE_IP"])
        async with self.client.ws_connect(self.base + "/events", params={"app": LAB_APP}, auth=self.login) as ws:
            print("Waiting for the dedicated lab Stasis channel.", file=sys.stderr, flush=True)
            while True:
                event = await ws.receive_json()
                if event.get("type") == "StasisStart" and event.get("args") == ["lab-echo"]:
                    break
            original = event["channel"]["id"]
            check(re.fullmatch(r"[A-Za-z0-9._-]+", original))
            async with AsyncExitStack() as cleanup:
                bridge = (await self.request("POST", "/bridges", params={"type": "mixing"}))["id"]
                check(re.fullmatch(r"[A-Za-z0-9._-]+", bridge))
                cleanup.push_async_callback(self.request, "DELETE", "/bridges/" + bridge, cleanup=True)
                external = await self.request("POST", "/channels/externalMedia", params={
                    "app": LAB_APP, "external_host": f"{listen}:{port}", "format": "ulaw",
                    "encapsulation": "rtp", "transport": "udp", "connection_type": "client", "direction": "both",
                })
                channel = external["id"]
                check(re.fullmatch(r"[A-Za-z0-9._-]+", channel) and channel != original)
                cleanup.push_async_callback(self.request, "DELETE", "/channels/" + channel, cleanup=True)

                async def variable(name):
                    reply = await self.request("GET", f"/channels/{channel}/variable", params={"variable": name})
                    return reply["value"]

                source = await variable("UNICASTRTP_LOCAL_ADDRESS")
                check(source == expected)
                remote = int(await variable("UNICASTRTP_LOCAL_PORT"))
                identity = str(uuid.uuid4())
                spec = session_spec(identity, listen, port, source, remote)
                await self.request("POST", "/v1/sessions/start", gateway=True, data=spec)
                cleanup.push_async_callback(self.request, "POST", "/v1/sessions/stop", gateway=True,
                                            data=dict(session_id=identity, reason="lab_complete"), cleanup=True)
                # The caller can send media as soon as the answer arrives.
                await self.request("POST", f"/bridges/{bridge}/addChannel",
                                   params={"channel": f"{original},{channel}"})
                await self.request("POST", f"/channels/{original}/answer")
                while True:
                    await asyncio.sleep(1)
                    stats = await self.request("GET", f"/v1/sessions/{identity}/stats", gateway=True)
                    if flowing(stats, spec):
                        return {name: stats[name] for name in ("packets_in", "packets_out")}


async def run(args):
    if args.probe == "spare-line":
        check(args.calls is not None and args.confirm_spare)
        reply = subprocess.check_output(["opensips-cli", "-x", "mi", "reg_list"], timeout=5,
                                        stderr=subprocess.DEVNULL)
        document_calls(json.loads(reply)["Records"], os.environ["TALKY_LAB_AOR"],
                       json.loads(args.calls.read_bytes()), datetime.now(timezone.utc))
        return {"registered": True, "two_call_records_checked": True}
    import aiohttp

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5), trust_env=False) as client:
        probe = Lab(client)
        async with asyncio.timeout(args.timeout):
            if args.probe == "echo":
                check(args.confirm_spare)
                return await probe.echo(args.port)
            return await probe.move()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("probe", choices=("echo", "move", "spare-line"))
    parser.add_argument("--confirm-spare", action="store_true", help="only an isolated spare test line is attached")
    parser.add_argument("--timeout", type=int, default=180)
    parser.add_argument("--port", type=int, default=32000)
    parser.add_argument("--calls", type=Path)
    parser.add_argument("--receipt", type=Path, required=True)
    args = parser.parse_args()
    try:
        check(1 <= args.timeout <= 900 and not args.receipt.exists())
        report = asyncio.run(run(args))
        with args.receipt.open("x", encoding="utf-8") as stream:
            json.dump({"probe": args.probe, "observed_utc": datetime.now(timezone.utc).isoformat(), **report}, stream)
        print(f"{args.probe} verified")
        return 0
    except Exception as exc:
        print(f"{args.probe} not verified ({type(exc).__name__})", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
