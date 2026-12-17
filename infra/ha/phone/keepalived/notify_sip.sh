#!/usr/bin/env bash
# keepalived state-change hook for the Asterisk pair (the active-Asterisk address).
#
# A static file: installed as it is in /etc/keepalived/talky/, owned by root,
# mode 0755. The rendered keepalived configuration calls it as:
#
#   notify_sip.sh <MASTER|BACKUP|FAULT|STOP> <state file>
#
# It writes the new state and the time to the state file and logs one line.
# Other jobs on this server read the file. It records the LAST TRANSITION; to
# know whether this server holds the address right now, look for the address
# itself (ip -o addr). It always exits 0: a hook must never disturb keepalived.
#
# State file (shell and systemd EnvironmentFile syntax), replaced atomically:
#   KEEPALIVED_PAIR=sip
#   KEEPALIVED_STATE=MASTER
#   KEEPALIVED_STATE_SINCE=2026-12-16T10:00:00Z
#   KEEPALIVED_STATE_EPOCH=1797415200
#
# KA_LOGGER names the logging tool (default logger); if it fails, the line
# goes to stderr instead.

set -u
export LC_ALL=C TZ=UTC
umask 022

PAIR=sip
STATE=${1:-}
STATE_FILE=${2:-}
LOGGER=${KA_LOGGER:-logger}

log_line() {
    timeout -k 1 2 "$LOGGER" -t talky-keepalived -- "$1" >/dev/null 2>&1 \
        || printf 'talky-keepalived: %s\n' "$1" >&2
}

write_state() {
    local dir=${STATE_FILE%/*} tmp
    [ -n "$dir" ] || dir=/
    if [ ! -d "$dir" ]; then
        mkdir -p -- "$dir" 2>/dev/null || return 1
    fi
    tmp="$dir/.${STATE_FILE##*/}.$$"
    if ! { printf 'KEEPALIVED_PAIR=%s\nKEEPALIVED_STATE=%s\nKEEPALIVED_STATE_SINCE=%s\nKEEPALIVED_STATE_EPOCH=%s\n' \
            "$PAIR" "$STATE" "$SINCE" "$EPOCH" > "$tmp"; } 2>/dev/null; then
        rm -f -- "$tmp" 2>/dev/null
        return 1
    fi
    if ! mv -f -- "$tmp" "$STATE_FILE" 2>/dev/null; then
        rm -f -- "$tmp" 2>/dev/null
        return 1
    fi
}

case "$STATE" in
    MASTER|BACKUP|FAULT|STOP) ;;
    *) log_line "pair=$PAIR ignored a call without a known state; the state file is unchanged"; exit 0 ;;
esac
case "$STATE_FILE" in
    /*) ;;
    *) log_line "pair=$PAIR state=$STATE not recorded: the state file must be an absolute path"; exit 0 ;;
esac

printf -v EPOCH '%(%s)T' -1
printf -v SINCE '%(%Y-%m-%dT%H:%M:%SZ)T' "$EPOCH"

if write_state; then
    log_line "pair=$PAIR state=$STATE since=$SINCE file=$STATE_FILE"
else
    log_line "pair=$PAIR state=$STATE since=$SINCE could not write $STATE_FILE"
fi
exit 0
