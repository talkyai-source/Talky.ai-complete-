#!/usr/bin/env bash
# Prepare systemd units on a fresh role host. Never start services here.
set -euo pipefail
here="$(cd "$(dirname "$0")" && pwd)"
backend="$(cd "$here/../.." && pwd)"
repo="$(cd "$backend/.." && pwd)"
infra="$backend/deploy/infra"
sip="$repo/infra/ha/phone/sip"
mode=plan
root=''
inventory=''
TALKY_ROLE_FILE=/etc/talky/role.env
while (($#)); do
    case "$1" in
        --stage) [[ "$mode" == plan ]]; mode=stage; root="${2:?new directory required}"; shift ;;
        --inventory) inventory="${2:?inventory required}"; shift ;;
        --role-file) TALKY_ROLE_FILE="${2:?role file required}"; shift ;;
        --apply) [[ "$mode" == plan ]]; mode=apply ;;
        --plan) ;;
        *) echo "Usage: $0 [--stage NEW_DIRECTORY | --apply] [--role-file FILE] [--inventory DIRECTORY]" >&2; exit 2 ;;
    esac
    shift
done
if [[ "$mode" == apply ]]; then
    [[ "$EUID" == 0 && "$TALKY_ROLE_FILE" == /etc/talky/role.env && ! -L "$TALKY_ROLE_FILE" ]] || exit 2
    [[ "$(stat -c '%u' "$TALKY_ROLE_FILE")" == 0 ]] || exit 2
    if [[ -e /etc/systemd/system/talky.target || -L /etc/systemd/system/talky.target ]]; then
        echo "Refusing installation over a single-server target" >&2
        exit 2
    fi
fi
[[ -f "$TALKY_ROLE_FILE" ]] || { echo "Missing role file" >&2; exit 2; }
. "$backend/deploy/roles/load-role.sh"
. "$here/role-units.sh"
printf 'unit %s\n' "${units[@]}"
printf 'enable %s\n' "${enabled[@]}"
[[ "$mode" != plan ]] || exit 0
if has_role app; then
    [[ -n "$inventory" && -d "$inventory" ]] || { echo 'Provide the reviewed APP inventory' >&2; exit 1; }
fi
if [[ "$mode" == stage ]]; then
    [[ ! -e "$root" && ! -L "$root" ]] || { echo 'Use a new staging directory' >&2; exit 1; }
    mkdir -m 0755 -- "$root"
    root="$(cd "$root" && pwd)"
fi
system="$root/etc/systemd/system"
bin="$root/opt/talky-infra/bin"
install -d -m 0755 "$system" "$bin" "$root/etc/sysctl.d" "$root/etc/systemd/journald.conf.d"
install -m 0644 "$infra/sysctl/99-talky.conf" "$root/etc/sysctl.d/"
install -m 0644 "$infra/systemd/journald-talky.conf" "$root/etc/systemd/journald.conf.d/"
dropin() {
    install -d -m 0755 "$system/$1.d"
    install -m 0644 "$2" "$system/$1.d/$3"
}
for unit in "${units[@]}"; do
    case "$unit" in
        talky-app.target|talky-wal-publish.*) source_file="$here/$unit" ;;
        talky-db-backup.service) source_file="$here/postgres-backup.service" ;;
        talklee-db-*) source_file="$repo/scripts/database/systemd/$unit" ;;
        talky-transfer-cleanup.*|talky-edge-inventory.*) source_file="$sip/systemd/$unit" ;;
        *) source_file="$here/../$unit" ;;
    esac
    install -m 0644 "$source_file" "$system/$unit"
    if [[ "$unit" == *.service ]]; then
        install -d -m 0755 "$system/$unit.d"
        printf '[Service]\nEnvironmentFile=/etc/talky/role.env\n' > "$system/$unit.d/10-server-role.conf"
    fi
done
if ! has_role app; then
    dropin talky-healthwatch.service "$here/host-watch.conf" 25-host-watch.conf
fi
if has_role app; then
    [[ -d "$root/etc/talky" ]] || install -d -m 0755 "$root/etc/talky"
    install -m 0644 "$here/timer-pool.env" "$root/etc/talky/timer-pool.env"
    install -m 0755 "$infra/wait-for-deps" "$infra/wait-for-deps-net" "$bin/"
    dropin nginx.service "$infra/systemd/nginx-restart.conf" 20-talky-restart.conf
    dropin nginx.service "$here/nginx-private.conf" 30-private.conf
    for service in api api-web; do
        dropin "talky-$service.service" "$here/app-no-asterisk.conf" 15-no-asterisk.conf
    done
    for service in api api-web dialer-worker reminder-worker voice-worker; do
        [[ "$service" != voice-worker || "$TALKY_SINGLETON" == yes ]] || continue
        dropin "talky-$service.service" "$infra/systemd/talky-remote-deps.conf" 20-remote-deps.conf
    done
    dropin talky-support-jobs.service "$here/timer-pool.conf" 30-pool.conf
    if [[ "$TALKY_SINGLETON" == yes ]]; then
        dropin talky-cleanup.service "$here/timer-pool.conf" 30-pool.conf
        dropin talky-migrate.service "$here/migration.conf" 30-migration.conf
    fi
    "${PYTHON:-python3}" -I "$repo/infra/ha/render.py" --inventory "$inventory" --node "$TALKY_SERVER_NAME" \
        --template "$repo/infra/ha/app/systemd/talky-dialer-worker.ha.conf.tmpl" \
        --out "$system/talky-dialer-worker.service.d/30-talky-call-owner.conf"
fi
if has_role sip; then
    install -m 0755 "$sip/bin/talky-holds-ip" "$sip/bin/talky-reconcile-stamp" "$sip/push-edge-inventory.sh" "$bin/"
    dropin talky-asterisk-reconcile.service "$sip/systemd/talky-asterisk-reconcile.service.d/receipt.conf" 30-receipt.conf
    dropin talky-trunk-status.service "$sip/systemd/talky-trunk-status.service.d/active.conf" 30-active.conf
    if [[ "${TALKY_ENABLE_SYNTHETIC:-no}" == yes ]]; then
        dropin talky-inbound-synthetic.service "$sip/systemd/talky-inbound-synthetic.service.d/active.conf" 30-active.conf
    fi
fi
if has_role db; then
    for service in talklee-db-backup-health talklee-db-basebackup; do
        dropin "$service.service" "$here/selected-backup-role.conf" 30-backup-role.conf
    done
    dropin talklee-db-basebackup.service "$here/base-archive.conf" 40-archive.conf
fi
if [[ "$mode" == apply ]]; then
    systemctl daemon-reload
    systemctl enable "${enabled[@]}"
fi
