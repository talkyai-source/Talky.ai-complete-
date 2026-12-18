"""Write each SIP trunk's REAL Asterisk registration state into the DB.

Run by talky-trunk-status.service every ~10s (one long-running loop). Reads
`asterisk -rx 'pjsip show registrations'` — the live truth — maps each
registration to its trunk, and updates tenant_sip_trunks.live_registration_status
+ live_status_checked_at. The Settings trunk card renders this (auto-refresh), so
the card reflects reality, never a frozen Test snapshot or dummy data.

Mapping:
  * registration trunk: namespaced registration ``trunk-<id>-reg`` must be
    registered and its endpoint must exist;
  * IP-auth trunk: loaded endpoint proves inbound configuration; outbound
    readiness separately requires a qualified reachable contact;
  * hand-managed platform default: use its configured registration/endpoint;
  * inactive trunk: ``inactive``.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import asyncpg

ENV_PATH = "/opt/talky/backend/.env"
DEFAULT_REG = "blazedigitel-reg"
DEFAULT_ENDPOINT = "blazedigitel-endpoint"
DEFAULT_PLATFORM_TRUNK_NAME = "platform-default"
# Longer than the API reload debounce plus the activation commit.
INACTIVE_CLEANUP_GRACE_S = 120
_STATUSES = ("Registered", "Rejected", "Unregistered", "Registering", "Stopped", "Failed")


def load_database_url() -> str:
    url = os.environ.get("DATABASE_URL")
    if url:
        return url
    with open(ENV_PATH, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("DATABASE_URL="):
                return line.partition("=")[2].strip().strip('"').strip("'")
    raise SystemExit("DATABASE_URL not found")


def _asterisk_cli(command: str) -> tuple[str, bool]:
    try:
        proc = subprocess.run(
            ["asterisk", "-rx", command],
            capture_output=True, text=True, timeout=10,
        )
    except Exception as exc:
        print(f"asterisk query failed command={command!r}: {exc}", file=sys.stderr)
        return "", False
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()[:300]
        print(
            f"asterisk query failed command={command!r} rc={proc.returncode}: {detail}",
            file=sys.stderr,
        )
        return proc.stdout or "", False
    return proc.stdout or "", True


def read_registrations() -> tuple[dict[str, str], bool]:
    """Return ``(registration-name -> status, query_succeeded)``."""
    out, ok = _asterisk_cli("pjsip show registrations")
    reg: dict[str, str] = {}
    for line in out.splitlines():
        if "/sip:" not in line:
            continue
        name = line.split("/sip:", 1)[0].strip()
        for s in _STATUSES:
            if re.search(rf"\b{s}\b", line):
                reg[name] = s.lower()
                break
    return reg, ok


def read_endpoints() -> tuple[set[str], bool]:
    """Return the PJSIP endpoint object names currently loaded by Asterisk."""
    out, ok = _asterisk_cli("pjsip show endpoints")
    endpoints: set[str] = set()
    for line in out.splitlines():
        match = re.match(r"^\s*Endpoint:\s+(\S+)", line)
        if not match:
            continue
        # Asterisk prints Endpoint/CID in this column.  Object names cannot
        # contain '/', so the part before it is the endpoint identity.
        name = match.group(1).split("/", 1)[0].strip()
        if name and not name.startswith("<"):
            endpoints.add(name)
    return endpoints, ok


def read_endpoint_contacts() -> tuple[dict[str, str], bool]:
    """Read qualified contacts grouped by their actual endpoint, not by login.

    A loaded endpoint, an open socket, and a successful REGISTER are not proof
    that the current outbound contact is reachable. Asterisk owns OPTIONS and
    its timeout; this timer only projects that result.
    """
    out, ok = _asterisk_cli("pjsip show endpoints")
    contacts: dict[str, list[str]] = {}
    endpoint = None
    for line in out.splitlines():
        match = re.match(r"^\s*Endpoint:\s+(\S+)", line)
        if match:
            name = match.group(1).split("/", 1)[0]
            endpoint = name if not name.startswith("<") else None
        elif endpoint and re.match(r"^\s*Contact:\s+", line):
            match = re.search(r"\s(Avail|Unavail|NonQual|Unknown)\s", line)
            if match:
                contacts.setdefault(endpoint, []).append(match.group(1))
    return {
        name: (
            "reachable"
            if "Avail" in states
            else "unreachable" if "Unavail" in states else "unknown"
        )
        for name, states in contacts.items()
    }, ok


def read_reg_failures() -> dict[str, str]:
    """registered-identity (number/login) -> 'CODE Reason' (e.g. '403 Forbidden')
    parsed from recent Asterisk registration-failure log lines, so the card can
    show the REAL reason a trunk is Rejected."""
    for path in ("/var/log/asterisk/messages.log", "/var/log/asterisk/full"):
        try:
            out = subprocess.run(
                ["tail", "-n", "500", path], capture_output=True, text=True, timeout=10,
            ).stdout
        except Exception:
            continue
        if not out:
            continue
        fails: dict[str, str] = {}
        pat = re.compile(
            r"(\d{3} [A-Za-z][A-Za-z ]*?) (?:fatal |temporal |non-fatal )?response "
            r"received.*registration attempt to 'sip:([^@]+)@"
        )
        for line in out.splitlines():
            m = pat.search(line)
            if m:
                fails[m.group(2).strip()] = m.group(1).strip()  # most-recent wins
        if fails:
            return fails
    return {}


def status_for(
    trunk: dict,
    reg: dict[str, str],
    endpoints: set[str],
    *,
    registrations_ok: bool = True,
    endpoints_ok: bool = True,
    contact_statuses: dict[str, str] | None = None,
    contacts_ok: bool = True,
) -> str:
    tid = trunk["id"]
    if not trunk["is_active"]:
        return "inactive"

    platform_name = os.getenv(
        "PLATFORM_SIP_TRUNK_NAME", DEFAULT_PLATFORM_TRUNK_NAME
    ).strip().lower()
    is_platform_default = str(trunk.get("trunk_name") or "").strip().lower() == platform_name
    endpoint_name = (
        os.getenv("TELEPHONY_PJSIP_OUTBOUND_ENDPOINT", DEFAULT_ENDPOINT)
        if is_platform_default
        else f"trunk-{tid}"
    )
    registration_name = (
        os.getenv("TELEPHONY_PJSIP_DEFAULT_REGISTRATION", DEFAULT_REG)
        if is_platform_default
        else f"trunk-{tid}-reg"
    )

    if not endpoints_ok:
        return "unknown"
    if endpoint_name not in endpoints:
        return "missing_config"

    contact = (contact_statuses or {}).get(endpoint_name, "unknown")
    register_enabled = bool((trunk.get("metadata") or {}).get("register"))
    ip_auth = not register_enabled and (
        not is_platform_default or (registrations_ok and registration_name not in reg)
    )
    if ip_auth:
        # Receiving a trusted inbound INVITE does not require the carrier to
        # answer our outbound OPTIONS. Keep endpoint/config proof separate;
        # outbound admission rejects loaded and requires reachable instead.
        return "reachable" if contacts_ok and contact == "reachable" else "loaded"
    if not contacts_ok:
        return "unknown"
    if contact == "unreachable":
        return "unreachable"

    # The platform-default row is hand-managed and its legacy metadata does
    # not carry register=true even though the global upstream may register.
    if register_enabled or is_platform_default:
        live = reg.get(registration_name)
        if live:
            return live if live != "registered" or contact == "reachable" else "unknown"
        if not registrations_ok:
            # Endpoint presence still proves an IP-auth platform trunk is
            # loaded, but it cannot prove a configured registration healthy.
            return "unknown"
        if is_platform_default and contact == "reachable":
            return "reachable"
        return "unregistered"

    return contact


def reconcile_inactive_config_files(rows, endpoints: set[str]) -> int:
    """Remove stale managed files and request one reload when cleanup is due.

    Deactivation is database-authoritative so calls are denied immediately.
    This root timer provides the durable second half: if the API could not
    reload Asterisk, the next run observes the still-loaded endpoint and
    retries without needing a separate worker or queue.
    """
    base = Path(os.getenv("TELEPHONY_PJSIP_CONF_DIR", "/etc/asterisk/pjsip.d"))
    platform_name = os.getenv(
        "PLATFORM_SIP_TRUNK_NAME", DEFAULT_PLATFORM_TRUNK_NAME
    ).strip().lower()
    cleanup_due = 0
    for row in rows:
        if row["is_active"]:
            continue
        if str(row["trunk_name"] or "").strip().lower() == platform_name:
            continue
        # An activation writes the file and reloads Asterisk inside its DB
        # transaction, so for a few seconds the row still reads inactive
        # (READ COMMITTED) while its file is legitimately present. Never
        # delete a file written within the grace window; the next
        # pass sees the committed state.
        tid = str(row["id"])
        target = base / f"trunk-{tid}.conf"
        # Freshness comes from the file's own mtime (written by activation),
        # not updated_at: this script's UPDATE bumps updated_at on every pass.
        try:
            if time.time() - target.stat().st_mtime < INACTIVE_CLEANUP_GRACE_S:
                continue
        except OSError:
            pass
        endpoint_loaded = f"trunk-{tid}" in endpoints
        try:
            file_present = target.exists()
            if file_present:
                target.unlink()
        except OSError as exc:
            print(f"inactive trunk file cleanup failed trunk={tid}: {exc}", file=sys.stderr)
            continue
        if file_present or endpoint_loaded:
            cleanup_due += 1
    if cleanup_due:
        _out, ok = _asterisk_cli("pjsip reload")
        if not ok:
            print(
                f"inactive trunk cleanup reload deferred count={cleanup_due}",
                file=sys.stderr,
            )
    return cleanup_due


async def main() -> None:
    edge = os.getenv("TALKY_TRUNK_REGISTRATION_SOURCE") == "edge"
    guarded = bool(os.getenv("TALKY_TRUNK_STATUS_WRITE_IF_LOCAL_IP", "").strip())
    if edge or guarded:
        if __package__:
            from .edge_registration_source import local_writer, read_edge
        else:
            from edge_registration_source import local_writer, read_edge
    reg, registrations_ok = ({}, False) if edge else read_registrations()
    endpoints, endpoints_ok = read_endpoints()
    contact_statuses, contacts_ok = read_endpoint_contacts()
    fails = {} if edge else read_reg_failures()
    conn = await asyncpg.connect(load_database_url())
    try:
        # This is a platform-wide maintenance task: it must observe every
        # tenant's trunks, and it opens a raw connection rather than going
        # through postgres_adapter, so nothing has set the tenant GUC for it.
        # Once the app role loses BYPASSRLS the 0013 policy
        #   COALESCE(NULLIF(current_setting('app.bypass_rls', TRUE),''
        #            )::boolean, FALSE) OR tenant_id = ...
        # evaluates FALSE on an unset GUC and this SELECT returns zero rows.
        # The loop below would then exit 0 having updated nothing, freezing
        # live_status_checked_at until evaluate_trunk_runtime() starts denying
        # every inbound call "trunk_not_ready" while `pjsip show registrations`
        # still reports Registered.
        await conn.execute("SET app.bypass_rls = 'true'")

        rows = await conn.fetch(
            "SELECT id, tenant_id, trunk_name, is_active, metadata, auth_username, sip_domain, deleted_at FROM tenant_sip_trunks"
        )
        if not rows:
            # Never fail quietly: a zero-row read here is indistinguishable from
            # a healthy no-op, and admission depends on this timestamp.
            print(
                "trunk status updater read 0 trunks — refusing to report success. "
                "Check that app.bypass_rls is honoured by the 0013 policy for this "
                "role, or that tenant_sip_trunks is genuinely empty.",
                file=sys.stderr,
            )
            raise SystemExit(2)
        # A deleted line (deleted_at, migration 0070) is inactive and invisible to
        # every API. It still goes through the stale-file cleanup, but gets no
        # status heartbeat: nothing reads it and it must not look alive.
        cleanup_count = reconcile_inactive_config_files(rows, endpoints)
        if guarded and not local_writer():
            return
        if edge:
            reg, registrations_ok = read_edge(rows)
        live_rows = [r for r in rows if r["deleted_at"] is None]
        for r in live_rows:
            raw = r["metadata"]
            md = raw if isinstance(raw, dict) else (
                json.loads(raw) if isinstance(raw, str) and raw else {}
            )
            st = status_for(
                {
                    "id": str(r["id"]),
                    "trunk_name": r["trunk_name"],
                    "is_active": r["is_active"],
                    "metadata": md,
                },
                reg,
                endpoints,
                registrations_ok=registrations_ok,
                endpoints_ok=endpoints_ok,
                contact_statuses=contact_statuses,
                contacts_ok=contacts_ok,
            )
            detail = None
            if st in ("rejected", "unregistered"):
                ident = (md.get("caller_id") or r["auth_username"] or "").strip()
                detail = fails.get(ident)
                if not detail and r["auth_username"]:
                    detail = fails.get(r["auth_username"].strip())
            elif st == "missing_config":
                detail = "Configured PJSIP endpoint is not loaded by Asterisk"
            elif st == "unknown":
                detail = "No current qualified SIP contact; inspect Asterisk contact status"
            elif st == "unreachable":
                detail = "Asterisk OPTIONS qualification timed out; the SIP contact is unavailable"
            elif st == "loaded":
                endpoint = (
                    os.getenv("TELEPHONY_PJSIP_OUTBOUND_ENDPOINT", DEFAULT_ENDPOINT)
                    if str(r["trunk_name"] or "").strip().lower() == os.getenv("PLATFORM_SIP_TRUNK_NAME", DEFAULT_PLATFORM_TRUNK_NAME).strip().lower()
                    else f"trunk-{r['id']}"
                )
                detail = (
                    "Outbound OPTIONS timed out; the inbound IP-auth endpoint remains loaded."
                    if contacts_ok and contact_statuses.get(endpoint) == "unreachable"
                    else "Inbound IP-auth endpoint loaded; outbound contact reachability is not confirmed."
                )
            if guarded and not local_writer():
                return
            await conn.execute(
                "UPDATE tenant_sip_trunks "
                "SET live_registration_status=$1, live_status_detail=$2, live_status_checked_at=NOW() "
                "WHERE id=$3 AND tenant_id=$4 AND deleted_at IS NULL",
                st, detail, r["id"], r["tenant_id"],
            )
    finally:
        await conn.close()
    print(
        f"updated {len(live_rows)} trunks; registrations_ok={registrations_ok}; "
        f"endpoints_ok={endpoints_ok}; registrations={reg}; "
        f"endpoint_count={len(endpoints)}; inactive_cleanup={cleanup_count}; failures={fails}"
    )


async def run_forever(interval_seconds: float) -> None:
    """One pass every ``interval_seconds`` inside a single long-running process.

    Until 2026-10-07 a systemd timer started a fresh interpreter for every pass
    (5,760 starts and fresh DB connections a day). A failed pass is logged and
    the loop carries on; systemd restarts the process if it ever dies.
    """
    while True:
        started = time.monotonic()
        try:
            await main()
        except SystemExit as exc:  # main() refuses to report a zero-row read as success
            print(f"trunk status pass failed (exit {exc.code}); retrying", file=sys.stderr)
        except Exception as exc:  # noqa: BLE001 - one bad pass must not stop the updater
            print(f"trunk status pass failed: {exc!r}; retrying", file=sys.stderr)
        await asyncio.sleep(max(1.0, interval_seconds - (time.monotonic() - started)))


def _loop_interval(argv: list[str]) -> float | None:
    if "--loop" not in argv:
        return None
    return float(argv[argv.index("--loop") + 1])


if __name__ == "__main__":
    _interval = _loop_interval(sys.argv[1:])
    if _interval is None:
        asyncio.run(main())
    else:
        asyncio.run(run_forever(_interval))
