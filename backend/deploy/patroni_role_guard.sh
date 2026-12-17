#!/usr/bin/env bash
# An intentional skip is distinct from loss of contact with Patroni.
set -euo pipefail
role="${TALKY_BACKUP_ROLE:-primary}"
case "$role" in primary|replica) ;; *) echo 'Invalid backup role' >&2; exit 2 ;; esac
addr="${TALKY_PRIVATE_IP:?local Patroni listener is required}"
[[ "$addr" =~ ^[0-9]{1,3}(\.[0-9]{1,3}){3}$ ]] || exit 2
status="$(curl --noproxy '*' --silent --show-error --connect-timeout 2 --max-time 4 \
    --output /dev/null --write-out '%{http_code}' "http://$addr:8008/$role")" || exit 2
case "$status" in
    200) exit 0 ;;
    503) exit 1 ;;
    *) echo 'Unexpected Patroni health response' >&2; exit 2 ;;
esac
