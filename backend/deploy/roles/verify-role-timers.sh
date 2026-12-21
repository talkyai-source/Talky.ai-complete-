#!/usr/bin/env bash
# Check timers for this role and flag any enabled singleton on another host.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
repo="$(cd "$here/../../.." && pwd)"
. "$here/load-role.sh"
. "$repo/backend/systemd/roles/role-units.sh"
rc=0
for timer in "${timers[@]}"; do
    if ! systemctl is-enabled --quiet "$timer" || ! systemctl is-active --quiet "$timer"; then
        printf 'missing or inactive %s\n' "$timer" >&2
        rc=1
    fi
done
for path in "$repo/backend/systemd/"*.timer "$repo/backend/systemd/roles/"*.timer \
            "$repo/scripts/database/systemd/"*.timer "$repo/infra/ha/phone/sip/systemd/"*.timer; do
    timer="${path##*/}"
    if [[ " ${timers[*]} " != *" $timer "* ]] &&
        { systemctl is-enabled --quiet "$timer" 2>/dev/null || systemctl is-active --quiet "$timer" 2>/dev/null; }; then
        printf 'unexpected timer %s\n' "$timer" >&2
        rc=1
    fi
done
exit "$rc"
