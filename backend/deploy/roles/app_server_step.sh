#!/usr/bin/env bash
# Root entry point on a provisioned APP node. It never invokes the installer.
set -euo pipefail
umask 077
action="${1:?step}"; candidate="${2:?commit}"; node="${3:?node}"; address="${4:?address}"; single="${5:?job placement}"
shift 5
sha() { [[ "$1" =~ ^([0-9a-f]{40}|[0-9a-f]{64})$ ]]; }
sha "$candidate"
[[ "$EUID" == 0 && "$node" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ ]]
repo=/opt/talky
backend="$repo/backend"
py="$backend/venv/bin/python"
settings="$backend/.env"
scripts="$backend/scripts"
TALKY_ROLE_FILE=/etc/talky/role.env
. "$backend/deploy/roles/load-role.sh"
. "$backend/systemd/roles/role-units.sh"
has_role app
[[ "$TALKY_SERVER_NAME" == "$node" && "$TALKY_PRIVATE_IP" == "$address" &&
   "$TALKY_SINGLETON" == "$single" && "$TALKY_DEPS_MODE" == network ]]
cd "$repo"
exec 9>/run/talky-role-release.lock
flock -n 9 || exit 1
work="/var/lib/talky/releases/$candidate"
stage="$work/candidate"
binary=/opt/talky/runtime/bin/voice_gateway
drain="${TALKY_LB_DRAIN_FILE:-/etc/nginx/talky-app/drain}"
port="${TALKY_LB_HEALTH_PORT:-8030}"
settle="${TALKY_LB_SETTLE_SECONDS:-35}"
[[ "$drain" == /etc/nginx/talky-app/* && "$drain" != *..* && "$port" =~ ^[0-9]+$ &&
   "$settle" =~ ^[1-9][0-9]{0,2}$ ]]
check_node() {
    "$py" -I "$scripts/ha/role_status.py" "$1" --node "$node" --env-file "$settings" \
        --candidate "$candidate" --stage "$stage"
}
untouched() {
    git diff --quiet && git diff --cached --quiet
}
verify_old_code() {
    sha "$1"
    "$py" -I "$scripts/verify_code_rollback.py" --repo "$repo" --target-sha "$1" --env-file "$settings" >/dev/null
}
lb_code() {
    curl --noproxy '*' --silent --show-error --output /dev/null --write-out '%{http_code}' \
        --max-time 5 "http://$address:$port/health"
}
lease_elsewhere() {
    [[ "$1" != "$node" && "$("$py" -I "$scripts/ha/phone_lock_holder.py" --env-file "$settings")" == "$1" ]]
}
drained() {
    [[ -f "$drain" && ! -L "$drain" && "$(cat "$drain")" == "$candidate" && "$(lb_code)" == 503 ]]
}
check_health() {
    local release="$1" path service pid
    sha "$release"
    [[ "$(git rev-parse HEAD)" == "$release" ]] || return 1
    for path in 8000/health 8000/api/v1/healthz/ready 8000/api/v1/healthz/deep 8001/health 18080/stats; do
        [[ "$(curl --noproxy '*' --silent --output /dev/null --max-time 5 \
            --write-out '%{http_code}' "http://127.0.0.1:$path")" == 200 ]] || return 1
    done
    for service in "${workers[@]}"; do
        systemctl is-active --quiet "$service" || return 1
    done
    for service in talky-api talky-api-web; do
        pid="$(systemctl show "$service" --property=MainPID --value)" || return 1
        [[ "$pid" =~ ^[1-9][0-9]*$ ]] || return 1
        "$py" -I "$scripts/set_release_version.py" --check-pid "$pid" --candidate-sha "$release" >/dev/null || return 1
        [[ "$(systemctl show "$service" --property=MainPID --value)" == "$pid" ]] || return 1
    done
    bash "$backend/deploy/roles/verify-role-timers.sh" || return 1
}
workers=(talky-api talky-api-web talky-dialer-worker talky-reminder-worker talky-voice-gateway)
if [[ "$single" == yes ]]; then workers+=(talky-voice-worker); fi
prepare() {
    [[ ! -e "$drain" && ! -L "$drain" && "$(lb_code)" == 200 ]]
    untouched
    git fetch --quiet origin main
    git merge-base --is-ancestor "$candidate" origin/main
    git merge-base --is-ancestor HEAD "$candidate"
    # Environment replacements follow a separate reviewed procedure.
    git diff --quiet HEAD "$candidate" -- backend/requirements.txt backend/requirements.lock
    if [[ ! -d "$work" ]]; then
        install -d -m 0700 "$work"
        mkdir "$stage"
        git archive "$candidate" | tar -x -C "$stage"
        VOICE_GATEWAY_BUILD_SHA="$candidate" bash "$stage/backend/scripts/build_voice_gateway_release.sh" "$work/gateway" >&2
        cp -p -- "$binary" "$work/previous-gateway"
        git rev-parse HEAD > "$work/previous"
        sha256sum "$work/gateway" "$work/previous-gateway" > "$work/checksums"
    fi
    [[ "$(cat "$work/previous")" == "$(git rev-parse HEAD)" ]]
    sha256sum --check --quiet "$work/checksums"
    (cd "$stage/backend" && "$py" -B -c 'import app.main') >&2
    check_node prepare
}
migrate() (
    [[ "$single" == yes && -s /etc/talklee/secrets/migration.env ]]
    [[ "$(cat "$work/previous")" == "$(git rev-parse HEAD)" ]]
    # Bind only this invocation of the one-shot migration to the candidate.
    override=/run/systemd/system/talky-migrate.service.d/90-candidate.conf
    install -d -m 0755 "$(dirname "$override")"
    (set -o noclobber; printf '[Service]\nWorkingDirectory=%s/backend\nExecStart=\nExecStart=%s -m alembic -c %s/backend/alembic.ini upgrade head\n' \
        "$stage" "$py" "$stage" > "$override")
    trap 'rm -f -- "$override"; systemctl daemon-reload' EXIT
    systemctl daemon-reload
    systemctl start talky-migrate.service
    check_node migrated
)
job_stopped() {
    local loaded state
    loaded=$(systemctl show "$1" --property=LoadState --value) || return 1
    state=$(systemctl show "$1" --property=ActiveState --value) || return 1
    [[ "$loaded" == loaded && ( "$state" == inactive || "$state" == failed ) ]]
}
change_release() {
    local old="$1" peer="$2" release gateway previous
    sha "$old"
    previous="$(git rev-parse HEAD)"
    [[ "$(cat "$work/previous")" == "$old" ]]
    drained
    lease_elsewhere "$peer"
    check_node idle
    untouched
    sha256sum --check --quiet "$work/checksums"
    if [[ "$action" == rollback ]]; then
        [[ "$previous" == "$candidate" || "$previous" == "$old" ]]
        verify_old_code "$old"
        release="$old"; gateway="$work/previous-gateway"
    else
        [[ "$previous" == "$old" ]]
        release="$candidate"; gateway="$work/gateway"
    fi
    # A process or timer must not import a mixture of two revisions.
    systemctl stop "${timers[@]}"
    for timer in "${timers[@]}"; do
        if ! job_stopped "${timer%.timer}.service"; then
            echo 'A scheduled job could not be confirmed stopped' >&2
            exit 1
        fi
    done
    lease_elsewhere "$peer"
    check_node idle
    systemctl stop "${workers[@]}"
    lease_elsewhere "$peer"
    git switch --detach "$release"
    install -o root -g admins -m 0750 "$gateway" "$binary.$candidate.new"
    mv -T -- "$binary.$candidate.new" "$binary"
    "$py" -I "$scripts/set_release_version.py" --env-file "$settings" --candidate-sha "$release" >/dev/null
    systemctl start "${workers[@]}" talky-app.target
    systemctl start "${timers[@]}"
}
run_step() {
    case "$action" in
        parity) "$py" -I "$scripts/ha/secret_parity.py" --env-file "$settings" --server-name "$node" ;;
        status|confirm-owner) check_node "$action" ;;
        prepare) prepare ;;
        migrate) migrate ;;
        compatibility) [[ "$(git rev-parse HEAD)" == "$1" ]]; verify_old_code "$1" ;;
        drain)
            lease_elsewhere "$1"
            [[ ! -e "$drain" && ! -L "$drain" && "$(lb_code)" == 200 ]]
            (set -C; printf '%s\n' "$candidate" > "$drain")
            drained
            sleep "$settle"
            drained
            ;;
        switch|rollback) change_release "$1" "$2" ;;
        health)
            for attempt in {1..30}; do
                if check_health "$1"; then return 0; fi
                sleep 2
            done
            exit 1
            ;;
        return)
            drained
            rm -- "$drain"
            local code
            if code=$(lb_code) && [[ "$code" == 200 ]] && sleep "$settle" &&
                code=$(lb_code) && [[ "$code" == 200 ]]; then
                return 0
            fi
            (set -C; printf '%s\n' "$candidate" > "$drain")
            exit 1
            ;;
        move)
            [[ "$1" =~ ^[A-Za-z0-9][A-Za-z0-9._-]*$ && "$1" != "$node" ]]
            bash "$backend/deploy/roles/move_phone_lock.sh" "$candidate" "$node" "$1"
            ;;
        *) exit 2 ;;
    esac
}
run_step "$@"
