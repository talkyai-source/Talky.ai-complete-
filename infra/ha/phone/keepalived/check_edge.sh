#!/usr/bin/env bash
# keepalived check for the SIP edge pair (the public SIP address and the
# private edge address, which move together).
#
# A static file: installed as it is in /etc/keepalived/talky/, owned by root,
# mode 0755. The rendered keepalived configuration passes the per-server values:
#
#   check_edge.sh --interface <private interface> [--ng <host:port>]
#                 [--mi-timeout <seconds>] [--ng-timeout <seconds>]
#
# --ng is rtpengine's ng control socket (default 127.0.0.1:2223). The two
# limits default to 1 s each (whole seconds 1-30); raise them in the rendered
# configuration only if the lab shows the real tools need it.
#
# Exit codes, checked in this order (cheapest first):
#   0   healthy
#   3   the private interface is not up (operstate up or unknown, and carrier 1)
#   1   OpenSIPS management request failed (1 s per request by default)
#   2   OpenSIPS cannot use the local relay, or its ng ping failed
#   64  usage error
# Tracked with weight 0: any failure puts the sync group in FAULT and both
# addresses move to the peer.
#
# Deliberately NOT looked at: Asterisk health and carrier registrations. Both
# edges share them, so a fault there would fail both edges at once, leave no
# server holding the addresses, and flap.
#
# Every external command runs under timeout(1), so a check never hangs
# keepalived. Overrides, for tests and unusual installs:
#   KA_OPENSIPS_CLI  the OpenSIPS management client (default opensips-cli),
#                    run as: <client> -x mi uptime and -x mi rtpengine_show
#   KA_PYTHON        checks the relay report on stdin and sends the ng ping (default python3),
#                    run as: <python> -I -c <code> <host> <port> <seconds>
#   KA_SYSFS_NET     where interface state is read (default /sys/class/net)

set -u
export LC_ALL=C

OPENSIPS_CLI=${KA_OPENSIPS_CLI:-opensips-cli}
PYTHON=${KA_PYTHON:-python3}
SYSFS_NET=${KA_SYSFS_NET:-/sys/class/net}
MI_TIMEOUT=1   # seconds for the management interface to answer (--mi-timeout)
NG_TIMEOUT=1   # seconds for rtpengine to answer the ping (--ng-timeout)
KILL_AFTER=1   # seconds after a timeout before SIGKILL
NAME=${0##*/}

# rtpengine's ng protocol over UDP: "<cookie> <bencoded dictionary>". The ping
# is d7:command4:pinge and rtpengine answers d6:result4:ponge.
NG_PING_CODE='
import json, os, socket, sys
host, port, wait = sys.argv[1], int(sys.argv[2]), float(sys.argv[3])
# A direct pong can arrive while OpenSIPS still refuses all media offers.
# This installation uses exactly one relay in the default set.
try:
    report = json.load(sys.stdin)
    if type(report) is not list or len(report) != 1:
        sys.exit(3)
    group = report[0]
    if type(group["Set"]) is not int or group["Set"] != 0:
        sys.exit(3)
    nodes = group["Nodes"]
    if type(nodes) is not list or len(nodes) != 1:
        sys.exit(3)
    node = nodes[0]
    expected = f"udp6:[{host}]:{port}" if ":" in host else f"udp:{host}:{port}"
    if (node["url"] != expected
            or type(node["disabled"]) is not int or node["disabled"] != 0
            or type(node["weight"]) is not int or node["weight"] <= 0):
        sys.exit(3)
except (ValueError, KeyError, TypeError, RecursionError):
    sys.exit(3)
cookie = ("talky%d" % os.getpid()).encode()
family = socket.AF_INET6 if ":" in host else socket.AF_INET
sock = socket.socket(family, socket.SOCK_DGRAM)
sock.settimeout(wait)
try:
    sock.sendto(cookie + b" d7:command4:pinge", (host, port))
    while True:
        data = sock.recvfrom(65535)[0]
        if data.startswith(cookie + b" "):
            break
except Exception:
    sys.exit(1)
sys.exit(0 if data[len(cookie) + 1:] == b"d6:result4:ponge" else 1)
'

usage() {
    printf 'usage: %s --interface <private interface> [--ng <host:port>] [--mi-timeout <seconds>] [--ng-timeout <seconds>]\n' "$NAME" >&2
    exit 64
}

whole_seconds() {  # whole_seconds <value>: 1 to 30; 0 would turn timeout(1) off
    [[ $1 =~ ^[1-9][0-9]?$ ]] && [ "$1" -le 30 ]
}

fail() {  # fail <exit code> <reason>
    printf '%s: %s\n' "$NAME" "$2" >&2
    exit "$1"
}

interface=""
ng="127.0.0.1:2223"
while [ "$#" -gt 0 ]; do
    case "$1" in
        --interface) [ "$#" -ge 2 ] || usage; interface=$2; shift 2 ;;
        --ng) [ "$#" -ge 2 ] || usage; ng=$2; shift 2 ;;
        --mi-timeout) [ "$#" -ge 2 ] || usage; MI_TIMEOUT=$2; shift 2 ;;
        --ng-timeout) [ "$#" -ge 2 ] || usage; NG_TIMEOUT=$2; shift 2 ;;
        *) usage ;;
    esac
done
[[ $interface =~ ^[A-Za-z0-9_.-]+$ ]] || usage
whole_seconds "$MI_TIMEOUT" && whole_seconds "$NG_TIMEOUT" || usage
[[ $ng =~ ^\[?([0-9A-Fa-f.:]+)\]?:([0-9]+)$ ]] || usage
ng_host=${BASH_REMATCH[1]}
ng_port=${BASH_REMATCH[2]}
[ "$ng_port" -ge 1 ] && [ "$ng_port" -le 65535 ] || usage

# 1. The private interface is up (read from sysfs: no command, cannot hang).
operstate=""
carrier=""
{ read -r operstate < "$SYSFS_NET/$interface/operstate"; } 2>/dev/null
{ read -r carrier < "$SYSFS_NET/$interface/carrier"; } 2>/dev/null
case "$operstate" in
    up|unknown) ;;
    *) fail 3 "private interface $interface is not up (operstate ${operstate:-unreadable})" ;;
esac
[ "$carrier" = 1 ] || fail 3 "private interface $interface has no carrier"

# 2. OpenSIPS answers its management interface.
if ! answer=$(timeout -k "$KILL_AFTER" "$MI_TIMEOUT" "$OPENSIPS_CLI" -x mi uptime 2>/dev/null); then
    fail 1 "OpenSIPS did not answer 'mi uptime' within ${MI_TIMEOUT} s"
fi
uptime_field='"up ?time"[[:space:]]*:'
shopt -s nocasematch
[[ $answer =~ $uptime_field ]] || fail 1 "OpenSIPS answered 'mi uptime' without an uptime"
shopt -u nocasematch

# 3. OpenSIPS has enabled the same relay that answers the direct ng ping.
if ! relays=$(timeout -k "$KILL_AFTER" "$MI_TIMEOUT" "$OPENSIPS_CLI" -x mi rtpengine_show 2>/dev/null); then
    fail 1 "OpenSIPS did not answer 'mi rtpengine_show' within ${MI_TIMEOUT} s"
fi
timeout -k "$KILL_AFTER" "$((NG_TIMEOUT + 1))" "$PYTHON" -I -c "$NG_PING_CODE" \
    "$ng_host" "$ng_port" "$NG_TIMEOUT" <<< "$relays" >/dev/null 2>&1
case $? in
    0) exit 0 ;;
    3) fail 2 "OpenSIPS did not report one enabled local rtpengine relay" ;;
    *) fail 2 "rtpengine did not answer an ng ping on $ng within ${NG_TIMEOUT} s" ;;
esac
