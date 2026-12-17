#!/usr/bin/env bash
# Render into a new staging directory. Apply only on a named, fresh SIP node.
set -euo pipefail
umask 027
here=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(cd "$here/../../../.." && pwd)
[[ $# == 3 || $# == 4 ]] || { echo "usage: $0 inventory sip1|sip2 stage [--apply]" >&2; exit 2; }
inventory=$1
node=$2
out=$3
[[ $node == sip1 || $node == sip2 ]] || exit 2
[[ $# == 3 || $4 == --apply ]] || exit 2
mkdir -m 0750 -- "$out"
for name in http.conf ari.conf rtp.conf pjsip.conf sip.env; do
    "${PYTHON:-python3}" -I "$root/infra/ha/render.py" --inventory "$inventory" \
        --node "$node" --template "$here/$name.tmpl" --out "$out/$name"
done
[[ $# == 4 ]] || exit 0
TALKY_ROLE_FILE=/etc/talky/role.env
[[ $EUID == 0 && -f "$TALKY_ROLE_FILE" && ! -L "$TALKY_ROLE_FILE" ]] || exit 1
[[ "$(stat -c '%u' "$TALKY_ROLE_FILE")" == 0 ]] || exit 1
. "$root/backend/deploy/roles/load-role.sh"
[[ $TALKY_SERVER_ROLES == sip && $TALKY_SERVER_NAME == "$node" ]] || exit 1
grep -Fxq "TALKY_SIP_NODE_IP=$TALKY_PRIVATE_IP" "$out/sip.env" || exit 1
for setting in SIP_ARI_USERS_FILE SIP_PLATFORM_CONTACT_FILE; do
    file=$(sed -n "s/^$setting=//p" "$out/sip.env")
    [[ $file =~ ^/etc/talky/secrets/[A-Za-z0-9_.-]+\.conf$ ]] || exit 1
    [[ -s "$file" && -f "$file" && ! -L "$file" ]] || exit 1
    [[ "$(stat -c '%u:%G:%a' "$file")" == 0:asterisk:640 ]] || exit 1
done
for path in /etc/talky/sip.env /etc/sysctl.d/90-talky-sip.conf; do
    [[ ! -e "$path" && ! -L "$path" ]] || exit 1
done
for name in http.conf ari.conf rtp.conf pjsip.conf; do
    if [[ -e /etc/asterisk/$name || -L /etc/asterisk/$name ]]; then
        echo "Existing $name requires review. Staged files left in place." >&2
        exit 1
    fi
done
install -d -m 0750 -o root -g asterisk /etc/asterisk
install -d -m 2770 -o asterisk -g asterisk /etc/asterisk/pjsip.d
install -m 0640 -o root -g asterisk "$out"/*.conf /etc/asterisk/
install -m 0640 -o root -g talky "$out/sip.env" /etc/talky/sip.env
printf '%s\n' 'net.ipv4.ip_nonlocal_bind=1' > /etc/sysctl.d/90-talky-sip.conf
sysctl -p /etc/sysctl.d/90-talky-sip.conf
echo "Configuration installed. Validate the dialplan and reconcile before starting Asterisk."
