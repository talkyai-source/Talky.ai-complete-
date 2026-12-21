#!/usr/bin/env bash
# Invoked only on the current owner. Graceful shutdown releases the lease;
# never delete it, overwrite it, or promote the peer by guessing.
set -euo pipefail
umask 077
root=/opt/talky/backend
py="$root/venv/bin/python"
settings="$root/.env"
candidate="${1:?commit}"
owner="${2:?current owner}"
peer="${3:?new owner}"
approval="$(mktemp /run/talky-freeze.XXXXXXXX)"
trap 'rm -f -- "$approval"' EXIT
head -c 65537 > "$approval"
[[ "$(stat -c %s "$approval")" -le 65536 ]]
check=("$py" -I "$root/scripts/ha/verify_role_step.py" --approval "$approval"
       --candidate "$candidate" --owner "$owner" --peer "$peer")
"${check[@]}"
for attempt in {1..30}; do
    "$py" -I "$root/scripts/ha/role_status.py" confirm-owner --node "$owner" --env-file "$settings" >/dev/null
    if "$py" -I "$root/scripts/observe_release_quiescence.py" --env-file "$settings" |
        "${check[@]}" --observe; then
        # Two distinct fresh reads under the attested traffic freeze.
        sleep 2
        "$py" -I "$root/scripts/observe_release_quiescence.py" --env-file "$settings" |
            "${check[@]}" --observe --consume /var/lib/talky/used-phone-transfers
        "$py" -I "$root/scripts/ha/role_status.py" confirm-owner --node "$owner" --env-file "$settings" >/dev/null
        systemctl stop talky-api.service
        for tick in {1..60}; do
            held="$("$py" -I "$root/scripts/ha/phone_lock_holder.py" --env-file "$settings" || true)"
            [[ "$held" == "$peer" ]] && exit 0
            [[ -z "$held" || "$held" == "$owner" ]] || exit 1
            sleep 2
        done
        # Restart in strict standby mode if the peer failed to take over.
        systemctl start talky-api.service
        echo 'Ownership handoff was not confirmed. Keep traffic frozen.' >&2
        exit 1
    fi
    sleep 3
done
echo 'Could not establish quiescence for the ownership handoff' >&2
exit 1
