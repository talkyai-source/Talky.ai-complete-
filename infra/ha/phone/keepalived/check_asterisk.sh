#!/usr/bin/env bash
# keepalived check for the Asterisk pair (the active-Asterisk address).
#
# A static file: installed as it is in /etc/keepalived/talky/, owned by root,
# mode 0755. The rendered keepalived configuration passes the per-server values
# as arguments. It runs in two modes, each tracked by its own vrrp_script:
#
#   check_asterisk.sh health --transport <pjsip transport name> [--timeout <seconds>]
#     0   Asterisk answers "core show uptime" within 2 s (--timeout, whole
#         seconds 1-30), and the transport facing the edge is loaded as a TCP
#         transport.
#     1   Asterisk did not answer "core show uptime" in time, or answered
#         without a system uptime.
#     2   the transport list did not come in time, or the transport is not
#         loaded as a TCP transport.
#     Tracked with weight 0: any failure puts this server in FAULT and the
#     address moves to the peer.
#
#   check_asterisk.sh stamp --stamp-file <path> [--max-age <seconds>]
#     0   the configuration reconciler's stamp is at most --max-age old
#         (default 600 s).
#     1   the stamp is older, missing or unreadable.
#     Tracked with a negative weight: this only LOWERS the priority. It is
#     never a fault, and it never runs Asterisk.
#
#   64  usage error (both modes).
#
# Deliberately NOT looked at: the live-call count, line registrations and
# "ari show apps" (the standby has no application connected). Each of them
# differs between a healthy active server and a healthy standby, or fails on
# both servers at once.
#
# Every external command runs under timeout(1), so a check never hangs
# keepalived. KA_ASTERISK names the Asterisk command line tool (default
# asterisk); tests point it at a stub.

set -u
export LC_ALL=C

ASTERISK=${KA_ASTERISK:-asterisk}
ASTERISK_TIMEOUT=2   # seconds for each "asterisk -rx" call (--timeout)
KILL_AFTER=1         # seconds after the timeout before SIGKILL
NAME=${0##*/}

usage() {
    printf 'usage: %s health --transport <name> [--timeout <seconds>]\n       %s stamp --stamp-file <absolute path> [--max-age <seconds>]\n' "$NAME" "$NAME" >&2
    exit 64
}

whole_seconds() {  # whole_seconds <value>: 1 to 30; 0 would turn timeout(1) off
    [[ $1 =~ ^[1-9][0-9]?$ ]] && [ "$1" -le 30 ]
}

fail() {  # fail <exit code> <reason>
    printf '%s: %s\n' "$NAME" "$2" >&2
    exit "$1"
}

asterisk_rx() {  # asterisk_rx <command>: prints Asterisk's answer
    timeout -k "$KILL_AFTER" "$ASTERISK_TIMEOUT" "$ASTERISK" -rx "$1" 2>/dev/null
}

check_health() {
    local transport="" answer loaded=no first second third rest
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --transport) [ "$#" -ge 2 ] || usage; transport=$2; shift 2 ;;
            --timeout) [ "$#" -ge 2 ] || usage; ASTERISK_TIMEOUT=$2; shift 2 ;;
            *) usage ;;
        esac
    done
    [[ $transport =~ ^[A-Za-z0-9_.-]+$ ]] || usage
    whole_seconds "$ASTERISK_TIMEOUT" || usage

    if ! answer=$(asterisk_rx 'core show uptime'); then
        fail 1 "Asterisk did not answer 'core show uptime' within ${ASTERISK_TIMEOUT} s"
    fi
    case "$answer" in
        *"System uptime:"*) ;;
        *) fail 1 "Asterisk answered 'core show uptime' without a system uptime" ;;
    esac

    if ! answer=$(asterisk_rx 'pjsip show transports'); then
        fail 2 "Asterisk did not list its transports within ${ASTERISK_TIMEOUT} s"
    fi
    # A loaded transport is a row "Transport:  <name>  <type>  <cos>  <tos>  <bind address>".
    while read -r first second third rest; do
        if [ "$first" = "Transport:" ] && [ "$second" = "$transport" ] && [ "${third,,}" = tcp ]; then
            loaded=yes
        fi
    done <<< "$answer"
    [ "$loaded" = yes ] || fail 2 "transport $transport is not loaded as a TCP transport"
    exit 0
}

check_stamp() {
    local stamp="" max_age=600 mtime now age
    while [ "$#" -gt 0 ]; do
        case "$1" in
            --stamp-file) [ "$#" -ge 2 ] || usage; stamp=$2; shift 2 ;;
            --max-age) [ "$#" -ge 2 ] || usage; max_age=$2; shift 2 ;;
            *) usage ;;
        esac
    done
    case "$stamp" in /*) ;; *) usage ;; esac
    [[ $max_age =~ ^[0-9]+$ ]] || usage

    [ -f "$stamp" ] || fail 1 "stamp $stamp is missing: priority lowered"
    mtime=$(timeout -k "$KILL_AFTER" 1 stat -c %Y -- "$stamp" 2>/dev/null) || fail 1 "cannot read the age of $stamp: priority lowered"
    [[ $mtime =~ ^[0-9]+$ ]] || fail 1 "cannot read the age of $stamp: priority lowered"
    printf -v now '%(%s)T' -1
    age=$(( now - mtime ))
    if [ "$age" -gt "$max_age" ]; then
        fail 1 "stamp $stamp is ${age} s old (more than ${max_age} s): priority lowered"
    fi
    exit 0
}

mode=${1:-}
[ "$#" -gt 0 ] && shift
case "$mode" in
    health) check_health "$@" ;;
    stamp) check_stamp "$@" ;;
    *) usage ;;
esac
