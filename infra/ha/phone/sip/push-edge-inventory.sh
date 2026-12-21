#!/usr/bin/env bash
# The two SSH aliases must pin the private hosts and a restricted receiver.
set -euo pipefail
umask 077
: "${EDGE1_PRIVATE_IP:?}" "${EDGE2_PRIVATE_IP:?}" "${ACTIVE_ASTERISK_IP:?}"
owns_address() {
    ip -o -4 addr show | awk -v addr="$ACTIVE_ASTERISK_IP" '
        { split($4, a, "/"); if (a[1] == addr) seen=1 }
        END { exit !seen }'
}
owns_address || exit 0
cd "${TALKY_BACKEND_DIR:-/opt/talky/backend}"
dir=/run/talky-edge-inventory
mkdir -p -m 0700 "$dir"
venv/bin/python -I scripts/render_edge_inventory.py --output "$dir" \
    --carriers /etc/talky/carrier-sources.json
result=0
for host in "$EDGE1_PRIVATE_IP" "$EDGE2_PRIVATE_IP"; do
    owns_address || exit 1
    [[ $host =~ ^10\.[0-9]+\.[0-9]+\.[0-9]+$ ]] || exit 1
    tar -C "$dir" -cf - address registrant inventory.sha256 |
        timeout 30 ssh -T -F /etc/talky/edge-sync.conf -o BatchMode=yes -o StrictHostKeyChecking=yes \
        -o ConnectTimeout=4 -p 8888 "talky-sync@$host" install-inventory || result=1
done
exit "$result"
