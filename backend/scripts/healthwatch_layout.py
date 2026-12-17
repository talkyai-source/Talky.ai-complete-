"""Per-node observations for a named deployment. No remote administration."""
import asyncio
import ipaddress
import json
import os
import re
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit
from urllib.request import build_opener, HTTPRedirectHandler, ProxyHandler


def _items(name):
    return [item.strip() for item in os.getenv(name, "").split(",") if item.strip()]


def _status(ok):
    return {"status": "ok" if ok else "alert"}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def _read(url):
    peer = urlsplit(url)
    if peer.scheme != "http" or peer.port not in (8008, int(os.getenv("TALKY_LB_HEALTH_PORT", "8030"))):
        raise ValueError("unexpected monitor endpoint")
    if not ipaddress.ip_address(peer.hostname).is_private:
        raise ValueError("expected a private address")
    with build_opener(ProxyHandler({}), _NoRedirect()).open(url, timeout=2) as response:
        if response.status != 200:
            raise ValueError("health request failed")
        return response.read(65536)


def cluster_status(payload):
    members = payload["members"]
    active = [m for m in members if m.get("role") in ("leader", "primary")]
    replicas = [m for m in members if m.get("role") in ("replica", "sync_standby")]
    good = len(active) == len(replicas) == 1 and active[0].get("state") == "running"
    lag = replicas[0].get("lag") if len(replicas) == 1 else None
    return {
        "database_leader": _status(good),
        "replication_lag": _status(
            type(lag) is int and 0 <= lag <= 1048576
            and replicas[0].get("state") in {"running", "streaming"}
        ),
    }


def local_addresses():
    lines = subprocess.check_output(
        ["ip", "-o", "-4", "addr", "show"], text=True, timeout=2,
        stderr=subprocess.DEVNULL,
    )
    return {line.split()[3].split("/")[0] for line in lines.splitlines()}


async def publish_addresses(redis, node, addresses):
    configured = set(_items("TALKY_HA_VIPS"))
    if configured:
        held = configured.intersection(addresses)
        await redis.set("talky:watch:addresses:" + node, json.dumps(sorted(held)), ex=150)


async def address_status(redis):
    checks = {}
    for pair, nodes in (("edge", ("edge1", "edge2")), ("sip", ("sip1", "sip2"))):
        expected = _items("TALKY_" + pair.upper() + "_VIPS")
        if not expected:
            continue
        raw = [await redis.get("talky:watch:addresses:" + node) for node in nodes]
        if any(value is None for value in raw):
            checks[pair + "_addresses"] = {"status": "unavailable"}
            continue
        held = [set(json.loads(value)) for value in raw]
        owners = [[i for i, group in enumerate(held) if addr in group] for addr in expected]
        checks[pair + "_addresses"] = _status(
            all(len(group) == 1 and group == owners[0] for group in owners)
        )
    return checks


async def phone_owner(redis, now):
    holder = await redis.get("telephony:ari_owner")
    if isinstance(holder, bytes):
        holder = holder.decode()
    missing = "talky:watch:owner-missing"
    if holder:
        await redis.delete(missing)
        known = _items("TALKY_APP_NODES") or ["app1", "app2"]
        node, _, incarnation = holder.partition(":")
        return _status(node in known and bool(re.fullmatch("[0-9a-f]{8}", incarnation)))
    await redis.set(missing, str(now), ex=600, nx=True)
    since = float(await redis.get(missing))
    return _status(0 <= now - since <= 120)


def receipt_status(path, max_age, now, *, restore=False):
    try:
        receipt = Path(path)
        if receipt.is_symlink() or not receipt.is_file():
            raise ValueError("expected a regular receipt")
        stamp = receipt.stat().st_mtime
        if restore:
            from datetime import datetime

            if receipt.stat().st_size > 65536:
                raise ValueError("invalid drill receipt")
            report = json.loads(receipt.read_bytes())
            if (report["operation"] != "pitr_restore" or report["status"] != "recovered"
                    or report["started"] is not True or report["mode"] != "target_time"):
                return _status(False)
            finished = datetime.fromisoformat(report["completed_at"].replace("Z", "+00:00"))
            if finished.tzinfo is None:
                raise ValueError("restore time needs a zone")
            stamp = finished.timestamp()
        return _status(0 <= now - stamp < max_age)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, OverflowError):
        return {"status": "unavailable"}


def write_edge_report(result, now, directory=Path("/var/lib/talky-ha-watch")):
    """Local status only. Edge hosts never receive a database or Redis login."""
    node = os.environ["TALKY_SERVER_NAME"]
    configured = set(_items("TALKY_HA_VIPS"))
    if node not in {"edge1", "edge2"} or not configured:
        raise ValueError("missing edge identity or addresses")
    report = {"node": node, "time": now, "held": sorted(configured.intersection(local_addresses())),
              "healthy": bool(result) and all(value["status"] == "ok" for value in result.values())}
    import tempfile

    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        path = Path(tmp) / "edge.json"
        path.write_text(json.dumps(report), encoding="utf-8")
        path.chmod(0o644)
        path.replace(directory / path.name)


def pull_edge(host):
    address = ipaddress.IPv4Address(host)
    if not address.is_private or address.is_loopback or address.is_link_local or address.is_unspecified:
        raise ValueError("expected a private edge address")
    data = subprocess.check_output([
        "ssh", "-T", "-F", "/etc/talky/edge-sync.conf", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
        "-o", "ConnectTimeout=2", "-p", "8888", f"talky-sync@{address}", "health-state",
    ], timeout=5, stderr=subprocess.DEVNULL)
    if len(data) > 2048:
        raise ValueError("invalid report")
    return json.loads(data)


async def relay_edge(redis, pair, report, now):
    if pair not in {"edge1", "edge2"} or report["node"] != pair:
        raise ValueError("unexpected edge report")
    age = now - report["time"]
    if not 0 <= age < 150 or type(report["healthy"]) is not bool:
        raise ValueError("stale or invalid edge report")
    held = report["held"]
    if not isinstance(held, list) or any(str(ipaddress.ip_address(value)) != value for value in held):
        raise ValueError("invalid addresses")
    # The relay cannot extend the life of stale data.
    remaining = max(1, int(150 - age))
    await redis.set("talky:watch:addresses:" + pair, json.dumps(held), ex=remaining)
    if report["healthy"]:
        await redis.delete("talky:healthwatch:failing:" + pair)
    else:
        await redis.set("talky:healthwatch:failing:" + pair, "edge_report:alert", ex=remaining)
    await redis.set("talky:healthwatch:last_run:" + pair, str(report["time"]), ex=remaining)
    return _status(report["healthy"])


async def local_target(redis, node):
    host = ipaddress.IPv4Address(os.environ["TALKY_PRIVATE_IP"])
    port = int(os.environ.get("TALKY_LB_HEALTH_PORT", "8030"))
    # Each listener already allows its own host and the load balancer.
    healthy = True
    try:
        await asyncio.to_thread(_read, f"http://{host}:{port}/health")
    except Exception:
        healthy = False
    await redis.set("talky:watch:target:" + node, "up" if healthy else "down", ex=150)
    return _status(healthy)


async def patroni_status(urls):
    async def snapshot(base):
        return json.loads(await asyncio.to_thread(_read, base.rstrip("/") + "/cluster"))

    if len(urls) != 2 or urls[0] == urls[1]:
        raise ValueError("expected both database addresses")
    snapshots = await asyncio.gather(*(snapshot(base) for base in urls))
    results = [cluster_status(data) for data in snapshots]
    leaders = {member["name"] for data in snapshots for member in data["members"]
               if member.get("role") in {"leader", "primary"}}
    return {
        "database_leader": _status(len(leaders) == 1 and all(
            data["database_leader"]["status"] == "ok" for data in results)),
        "replication_lag": _status(all(data["replication_lag"]["status"] == "ok" for data in results)),
    }


async def observe(redis):
    roles = os.getenv("TALKY_SERVER_ROLES", "all").replace(",", " ").split()
    node = os.getenv("TALKY_SERVER_NAME", "")
    if "all" in roles or not node:
        return {}
    checks = {}
    if _items("TALKY_HA_VIPS"):
        try:
            await publish_addresses(redis, node, await asyncio.to_thread(local_addresses))
            checks["address_publish"] = _status(True)
        except Exception:
            checks["address_publish"] = {"status": "unavailable"}
    if "sip" in roles and "edge" not in roles:
        try:
            pair = {"sip1": "edge1", "sip2": "edge2"}[node]
            report = await asyncio.to_thread(pull_edge, os.environ["TALKY_EDGE_WATCH_HOST"])
            checks["edge_report"] = await relay_edge(redis, pair, report, time.time())
        except Exception:
            checks["edge_report"] = {"status": "unavailable"}
    if "db" in roles:
        for name, days in (("backup", 1.1), ("restore", 35)):
            path = os.getenv("TALKY_" + name.upper() + "_RECEIPT")
            if path:
                checks[name + "_age"] = receipt_status(path, days * 86400, time.time(), restore=name == "restore")
    if "app" not in roles:
        return checks
    try:
        checks["app_target"] = await local_target(redis, node)
    except Exception:
        checks["app_target"] = {"status": "unavailable"}
    if os.getenv("TALKY_SINGLETON") != "yes":
        return checks
    try:
        checks["phone_owner"] = await phone_owner(redis, time.time())
        checks.update(await address_status(redis))
        status = await redis.info("replication")
        checks["redis_master"] = _status(status.get("role") == "master")
        nodes = _items("TALKY_APP_NODES") or ["app1", "app2"]
        targets = [await redis.get("talky:watch:target:" + app) for app in nodes]
        checks["app_targets"] = _status(
            len(set(nodes)) == 2 and all(value in ("up", b"up") for value in targets)
        )
    except Exception:
        checks["layout_redis"] = {"status": "unavailable"}
    try:
        checks.update(await patroni_status(_items("TALKY_PATRONI_URLS")))
    except Exception:
        checks["database_leader"] = {"status": "unavailable"}
    return checks
