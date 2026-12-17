"""Project generated PJSIP sections onto the optional private SIP edge."""
import ipaddress
import os
import re


def project_edge(lines: list[str], trunk_id: str) -> list[str]:
    address = os.getenv("TELEPHONY_SIP_EDGE_PROXY", "").strip()
    if not address:
        return lines
    host, sep, port = address.partition(":")
    proxy = ipaddress.IPv4Address(host)
    media = ipaddress.IPv4Address(os.getenv("ACTIVE_ASTERISK_IP", "").strip())
    if sep and port != "5060":
        raise ValueError("The private edge listens on port 5060")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", trunk_id):
        raise ValueError("Invalid trunk ID for SIP identification")
    registration = os.getenv("TELEPHONY_SIP_EDGE_REGISTRATION", "edge").strip().lower()
    if registration not in {"edge", "asterisk"}:
        raise ValueError("Unknown edge registration mode")
    transport = os.getenv("ASTERISK_EDGE_TRANSPORT", "transport-edge-tcp")
    if not re.fullmatch(r"[A-Za-z0-9_-]+", transport):
        raise ValueError("Invalid edge transport name")
    via = f"outbound_proxy=sip:{proxy}:5060\\;transport=tcp\\;lr"
    output = []
    skip = False
    for line in lines:
        if line.startswith("["):
            skip = registration == "edge" and line == f"[trunk-{trunk_id}-reg]"
        if skip or line.startswith("outbound_proxy="):
            continue
        if line.startswith("transport="):
            line = f"transport={transport}"
        elif line.startswith("match="):
            line = f"match_header=X-Talky-Trunk-Id: {trunk_id}"
        output.append(line)
        if line in {"type=endpoint", "type=aor", "type=registration"}:
            output.append(via)
        if line == "type=endpoint":
            output.extend([f"media_address={media}", "bind_rtp_to_media_address=yes"])
    return output
