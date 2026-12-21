"""Read the active edge's reduced registration view over the private link."""
import ipaddress
import json
import os
import subprocess


def local_writer():
    required = os.getenv("TALKY_TRUNK_STATUS_WRITE_IF_LOCAL_IP", "").strip()
    if not required:
        return True
    ipaddress.IPv4Address(required)
    listing = subprocess.check_output(["ip", "-o", "-4", "addr", "show"],
                                      text=True, timeout=2, stderr=subprocess.DEVNULL)
    return any(line.split()[3].split("/")[0] == required
               for line in listing.splitlines() if len(line.split()) >= 4)


def registration_status(rows, records):
    by_aor = {}
    for item in records:
        aor = item["AOR"]
        if aor in by_aor:
            raise ValueError("Ambiguous registration state")
        by_aor[aor] = ("registered" if item["state"] == "REGISTERED_STATE"
                       and item["enabled"] == "yes" else "unregistered")
    statuses = {}
    for row in rows:
        if not row["is_active"] or row["deleted_at"] or not row["auth_username"]:
            continue
        aor = f"sip:{row['auth_username']}@{row['sip_domain'].lower()}"
        if aor in by_aor:
            statuses[f"trunk-{row['id']}-reg"] = by_aor[aor]
    return statuses


def read_edge(rows):
    try:
        host = ipaddress.IPv4Address(os.environ["EDGE_PRIVATE_VIP"])
        if not host.is_private or host.is_loopback or host.is_link_local:
            raise ValueError("Expected private edge")
        output = subprocess.check_output([
            "ssh", "-T", "-F", "/etc/talky/edge-sync.conf", "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=2", "-p", "8888", f"talky-sync@{host}", "registration-state",
        ], timeout=5, stderr=subprocess.DEVNULL)
        return registration_status(rows, json.loads(output)), True
    except (OSError, ValueError, TypeError, KeyError, subprocess.SubprocessError):
        return {}, False
