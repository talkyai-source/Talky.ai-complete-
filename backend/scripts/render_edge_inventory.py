"""Prepare private OpenSIPS tables from the reconciler's accepted trunk set.

The carrier list is an operator-reviewed mapping from SIP domains to source
addresses. A tenant-supplied DNS name must never extend the firewall.
"""
import argparse
import asyncio
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import sys
from tempfile import TemporaryDirectory
from uuid import UUID

import asyncpg

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from scripts import reconcile_pjsip_configs as reconcile
from app.domain.services.telephony.inbound_address import EXTENSION_PREFIX

REG = ("id(int,auto) registrar(string) proxy(string,null) aor(string) "
       "third_party_registrant(string,null) username(string,null) password(string,null) "
       "binding_URI(string) binding_params(string,null) expiry(int,null) "
       "forced_socket(string,null) cluster_shtag(string,null) state(int)")
ADDR = ("id(int,auto) grp(int) ip(string) mask(int) port(int) proto(string) "
        "pattern(string,null) context_info(string,null)")


def _escape(value):
    text = str(value)
    if any(ord(c) < 32 or ord(c) == 127 for c in text):
        raise ValueError("Control character in registration")
    return text.replace("\\", "\\\\").replace(":", "\\:")


def _row(*values):
    return ":".join(map(_escape, values))


def render(rows, routes, carriers, private, public, decrypt, mode="edge"):
    if mode not in {"edge", "asterisk"}:
        raise ValueError("Unknown registration mode")
    public = str(ipaddress.IPv4Address(public))
    peers = [str(ipaddress.IPv4Address(v)) for v in private]
    if len(peers) != 3 or len(set(peers)) != 3:
        raise ValueError("Expected both SIP nodes and the active address")
    addresses = [ADDR] + [
        _row(i, 1, addr, 32, 0, "tcp", "", "sip-server-" + name)
        for i, (addr, name) in enumerate(zip(peers, ("sip1", "sip2", "active")), 1)
    ]
    registrants = [REG]
    mapped, accounts = {}, set()
    active = {}
    for row in rows:
        if not row.get("is_active", True) or row.get("deleted_at"):
            continue
        tid = str(UUID(str(row["id"])))
        active[tid] = row
    for tid, row in sorted(active.items()):
        line = reconcile.build_trunk_config_input(row, decrypted_password=None)
        domain = line.sip_domain.lower()
        if (not re.fullmatch(r"[a-z0-9.-]+", domain)
                or not isinstance(carriers.get(domain), list) or not carriers[domain]):
            raise ValueError("No reviewed carrier source addresses")
        sources = {ipaddress.IPv4Address(addr) for addr in carriers[domain]}
        for addr in sources:
            if (addr.is_unspecified or addr.is_loopback or addr.is_multicast or addr.is_reserved
                    or str(addr) in peers or addr.is_link_local or str(addr) == public):
                raise ValueError("Invalid carrier source")
            for route in routes:
                if route.trunk_id != tid:
                    continue
                if str(row["tenant_id"]) != str(route.tenant_id):
                    raise ValueError("Assignment mismatch")
                if not re.fullmatch(r"[0-9]{1,64}", route.account):
                    raise ValueError("Invalid routing account")
                numbers = {route.account}
                if route.did != EXTENSION_PREFIX + route.account:
                    if not re.fullmatch(r"\+?[0-9]{1,64}", route.did):
                        raise ValueError("Invalid inbound number")
                    numbers.add(route.did)
                assignment = (tid, route.account)
                for number in numbers:
                    if mapped.setdefault((str(addr), number), assignment) != assignment:
                        raise ValueError("Ambiguous inbound mapping")
            # Keep-alives and outbound dialogs still need a source match.
            mapped[(str(addr), "__unassigned__")] = None
        if not line.register or mode == "asterisk":
            continue
        user = line.auth_username or ""
        if not re.fullmatch(r"[A-Za-z0-9_.+-]+", user) or (user, domain) in accounts:
            raise ValueError("Missing or duplicate registration")
        accounts.add((user, domain))
        if not row.get("auth_password_encrypted"):
            raise ValueError("Missing registration material")
        material = decrypt(str(row["auth_password_encrypted"]))
        if not material:
            raise ValueError("Empty registration material")
        transport = line.transport.lower()
        if transport not in {"udp", "tcp"} or not 1 <= line.port <= 65535:
            raise ValueError("Unsupported carrier transport")
        expiry = line.register_interval
        if not 60 <= expiry <= 86400:
            raise ValueError("Invalid registration lifetime")
        registrants.append(_row(
            len(registrants), f"sip:{domain}:{line.port};transport={transport}", "",
            f"sip:{user}@{domain}", "", user, material, f"sip:{user}@{public}:5060",
            "", expiry, f"{transport}:{public}:5060", "lines/1", 0,
        ))
    for (addr, number), assignment in sorted(mapped.items()):
        identity = "@".join(assignment) if assignment else "unassigned"
        addresses.append(_row(len(addresses), 2, addr, 32, 0, "any", number,
                              "carrier-" + identity))
    return {"address": ("\n".join(addresses) + "\n").encode(),
            "registrant": ("\n".join(registrants) + "\n").encode()}


def publish(directory, files, check):
    digest = hashlib.sha256(b"".join(files[name] for name in sorted(files))).hexdigest()
    payload = {**files, "inventory.sha256": (digest + "\n").encode()}
    if check:
        return all((directory / name).is_file() and not (directory / name).is_symlink()
                   and (directory / name).read_bytes() == data for name, data in payload.items())
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    if directory.is_symlink() or directory.stat().st_mode & 0o077:
        raise ValueError("Require a private inventory directory")
    with TemporaryDirectory(dir=directory) as staging:
        for name, data in payload.items():
            tmp = Path(staging) / name
            tmp.write_bytes(data)
            tmp.chmod(0o600)
            tmp.replace(directory / name)
    return True


async def current_rows(pool):
    rows = await reconcile.fetch_reconciliation_rows(
        pool, platform_trunk_name=reconcile.platform_default_trunk_name()
    )
    # The reconciler selects active trunks but its projection predates soft
    # deletion. Retain only rows whose tenant and line still match.
    if not rows:
        return []
    # The reconciler's read transaction has ended. A bare pool read has
    # no tenant context and a restricted runtime role would see zero rows.
    grouped = {}
    for row in rows:
        grouped.setdefault(row["tenant_id"], set()).add(row["id"])
    allowed = set()
    for tenant, ids in grouped.items():
        async with reconcile.acquire_with_tenant(pool, str(tenant)) as conn:
            visible = await conn.fetch(
                """SELECT t.tenant_id, t.id FROM tenant_sip_trunks AS t
                   JOIN unnest($1::uuid[], $2::uuid[]) AS requested(tenant_id, id)
                     ON t.tenant_id = requested.tenant_id AND t.id = requested.id
                  WHERE t.deleted_at IS NULL AND t.is_active = TRUE""",
                [tenant] * len(ids), list(ids),
            )
            allowed.update((r["tenant_id"], r["id"]) for r in visible
                           if r["tenant_id"] == tenant and r["id"] in ids)
    return [r for r in rows if (r["tenant_id"], r["id"]) in allowed]


async def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--carriers", type=Path, required=True)
    args = parser.parse_args()
    pool = await asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=1)
    try:
        rows = await current_rows(pool)
    finally:
        await pool.close()
    decrypt = reconcile.get_encryption_service().decrypt
    with TemporaryDirectory() as scratch:
        accepted = reconcile.build_candidate_set(
            rows, candidate_dir=Path(scratch) / "conf", decrypt_password=decrypt,
        )
        if accepted.invalid_trunks:
            raise ValueError("Invalid trunk inventory")
        data = render(rows, accepted.routes, json.loads(args.carriers.read_text()),
                      [os.environ[n] for n in ("SIP1_PRIVATE_IP", "SIP2_PRIVATE_IP",
                                               "ACTIVE_ASTERISK_IP")],
                      os.environ["PUBLIC_SIP_IP"], decrypt,
                      os.getenv("TELEPHONY_SIP_EDGE_REGISTRATION", "edge"))
    return 0 if publish(args.output, data, args.check) else 1


if __name__ == "__main__":
    os.umask(0o077)
    try:
        sys.exit(asyncio.run(main()))
    except Exception as exc:
        print("Inventory refused:", type(exc).__name__, file=sys.stderr)
        sys.exit(2)
