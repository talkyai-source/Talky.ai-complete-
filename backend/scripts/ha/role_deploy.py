#!/usr/bin/env python3
"""Roll out one pinned application release. No DB, edge or SIP binaries are changed."""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
from ipaddress import IPv4Address
import json
from pathlib import Path
import re
import secrets
import shlex
import subprocess
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parent))
import secret_parity as parity
from verify_role_step import Refused, require, validate_move, validate_standby

ROOT = Path(__file__).resolve().parents[3]
REMOTE = "/opt/talky/backend/deploy/roles/app_server_step.sh"
NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,126}")
COMMIT = re.compile(r"(?:[0-9a-f]{40}|[0-9a-f]{64})")


@dataclass(frozen=True)
class Node:
    name: str
    target: str
    address: str
    singleton: bool


def topology(lines):
    apps = []
    names, hosts, addresses = set(), set(), set()
    for line in lines:
        fields = line.partition("#")[0].split()
        if not fields:
            continue
        require(len(fields) == 5)
        node, host, roles, address, leader = fields
        require(NAME.fullmatch(node) and all(NAME.fullmatch(part) for part in host.split("@")))
        require(host.count("@") <= 1 and leader in {"yes", "no"})
        ip = IPv4Address(address)
        require(ip.is_private and not ip.is_loopback and not ip.is_unspecified and not ip.is_link_local)
        alias = host.split("@")[-1].lower()
        require(node not in names and alias not in hosts and address not in addresses)
        names.add(node)
        hosts.add(alias)
        addresses.add(address)
        role_set = set(roles.split(","))
        require(role_set <= {"app", "db", "sip", "edge"})
        if "app" in role_set:
            apps.append(Node(node, host, address, leader == "yes"))
        else:
            require(leader == "no")
    require(len(apps) == 2 and sum(n.singleton for n in apps) == 1)
    return tuple(apps)


def freeze(ref, apply):
    def git(*args):
        return subprocess.run(["git", *args], cwd=ROOT, check=True, text=True, capture_output=True).stdout.strip()

    candidate = git("rev-parse", "--verify", "--end-of-options", ref + "^{commit}")
    require(COMMIT.fullmatch(candidate))
    if apply:
        require(not git("status", "--porcelain", "--untracked-files=no"))
        git("fetch", "--quiet", "origin", "main")
        for revision in (candidate, git("rev-parse", "HEAD")):
            git("merge-base", "--is-ancestor", revision, "origin/main")
    return candidate


def remote(node, action, candidate, *args, data=""):
    command = ["sudo", "-n", "/bin/bash", REMOTE, action, candidate, node.name,
               node.address, "yes" if node.singleton else "no", *args]
    completed = subprocess.run(
        ["ssh", "-T", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes", "-o", "ConnectTimeout=8",
         node.target, shlex.join(command)], input=data, check=True, text=True, capture_output=True, timeout=1500,
    )
    return completed.stdout.strip()


def check_ownership(nodes, state):
    require(len(state) == 2)
    owners = []
    for node, report in zip(nodes, state):
        require(report["node"] == node.name and report["telephony_enabled"] is True)
        require(type(report["owner"]) is bool)
        if report["owner"]:
            require(report["connected"] is True)
            owners.append(node)
    require(len(owners) == 1 and all(r["holder"] == owners[0].name for r in state))
    return owners[0]


def verify_settings(nodes, reports):
    for node, report in zip(nodes, reports):
        require(report["server"] == node.name and not parity._report_problem(report))
        marks = {item["name"]: item["mark"] for item in report["names"]}
        require(all(re.fullmatch(r"[0-9a-f]{16}", marks[name]) for name in parity.BUILTIN_NAMES[:6]))
    differences, _ = parity.compare_reports(*reports)
    require(not differences)


def rollout(nodes, candidate, approval_path, invoke=remote, pause=time.sleep):
    require(COMMIT.fullmatch(candidate))

    def step(node, action, *args, data=""):
        print(f"{node.name} {action}", file=sys.stderr, flush=True)
        return invoke(node, action, candidate, *args, data=data)

    def inspect():
        reports = [json.loads(step(node, "status")) for node in nodes]
        return check_ownership(nodes, reports), {node: report for node, report in zip(nodes, reports)}

    salt = secrets.token_hex(32) + "\n"
    verify_settings(nodes, [json.loads(step(node, "parity", data=salt)) for node in nodes])
    owner, status = inspect()
    standby = next(n for n in nodes if n != owner)
    singleton = next(n for n in nodes if n.singleton)
    validate_standby(status[standby], standby.name, owner.name)
    prepared = {node: json.loads(step(node, "prepare")) for node in nodes}
    for result in prepared.values():
        require(COMMIT.fullmatch(result["old"]) and result["candidate"] == candidate)
        require(type(result["migration"]) is bool)
    require(prepared[owner]["migration"] == prepared[standby]["migration"])
    migration = prepared[owner]["migration"]
    if migration:
        step(singleton, "migrate")
        for node in nodes:
            step(node, "compatibility", prepared[node]["old"])

    def update(node, serving, stopped=False):
        if not stopped:
            observed, current = inspect()
            require(observed == serving)
            validate_standby(current[node], node.name, serving.name)
        else:
            require(step(serving, "confirm-owner") == serving.name)
        step(node, "drain", serving.name)
        try:
            require(step(serving, "confirm-owner") == serving.name)
            step(node, "switch", prepared[node]["old"], serving.name)
            step(node, "health", candidate)
            observed, current = inspect()
            require(observed == serving)
            validate_standby(current[node], node.name, serving.name)
        except Exception:
            # Do not undo a migration or silently resume traffic on a broken host.
            if not migration and step(serving, "confirm-owner") == serving.name:
                step(node, "rollback", prepared[node]["old"], serving.name)
                step(node, "health", prepared[node]["old"])
                healthy_owner, _ = inspect()
                require(healthy_owner == serving)
                step(node, "return")
            raise
        step(node, "return")

    update(standby, owner)
    observed, current = inspect()
    require(observed == owner)
    validate_standby(current[standby], standby.name, owner.name)
    # The operator can supply the freeze only once the standby is back.
    approval = json.loads(approval_path.read_bytes())
    validate_move(approval, candidate, owner.name, standby.name, datetime.now(timezone.utc))
    step(owner, "move", standby.name, data=json.dumps(approval))
    for _ in range(60):
        try:
            if step(standby, "confirm-owner") == standby.name:
                break
        except (subprocess.SubprocessError, Refused):
            pass
        pause(2)
    else:
        raise Refused("updated node did not take ownership")
    update(owner, standby, stopped=True)
    observed, _ = inspect()
    require(observed == standby)
    for node in nodes:
        step(node, "health", candidate)
    return standby.name


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path, required=True)
    parser.add_argument("--ref", default="HEAD")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--move-approval", type=Path)
    args = parser.parse_args()
    try:
        nodes = topology(args.topology.read_text(encoding="utf-8").splitlines())
        require(not args.apply or args.move_approval is not None)
        candidate = freeze(args.ref, args.apply)
        if not args.apply:
            print("plan", candidate, *(n.name for n in nodes))
            return 0
        print("verified", candidate, "owner", rollout(nodes, candidate, args.move_approval))
        return 0
    except (ValueError, TypeError, OSError, KeyError, AttributeError, subprocess.SubprocessError, parity.ParityError) as exc:
        print(f"deployment stopped ({type(exc).__name__}). Check each drain and the phone lease before retrying.",
              file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
