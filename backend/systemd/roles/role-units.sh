# Source after load-role.sh. This is the shared install and audit list.
has_role() {
    [[ " $TALKY_SERVER_ROLES " == *" $1 "* ]]
}
[[ -f "$TALKY_ROLE_FILE" && "$TALKY_SERVER_ROLES" != all ]] || {
    echo 'An explicit, dedicated role file is required' >&2
    return 1
}
[[ "$TALKY_SERVER_NAME" =~ ^[a-zA-Z0-9][a-zA-Z0-9._-]*$ && -n "$TALKY_PRIVATE_IP" ]] || {
    echo 'Set the node name and its private address' >&2
    return 1
}
units=(talky-notify@.service)
enabled=()
timers=()
jobs() {
    local job
    for job in "$@"; do
        units+=("$job.service" "$job.timer")
        timers+=("$job.timer")
        enabled+=("$job.timer")
    done
}
jobs talky-healthwatch
if has_role app; then
    [[ "$TALKY_DEPS_MODE" == network ]] || { echo 'APP requires network mode' >&2; return 1; }
    grep -Eq '^TALKY_SINGLETON=(yes|no)[[:space:]]*$' "$TALKY_ROLE_FILE" || {
        echo 'Choose the singleton explicitly on each application server' >&2
        return 1
    }
    units+=(talky-api.service talky-api-web.service talky-voice-gateway.service
            talky-dialer-worker.service talky-reminder-worker.service talky-app.target)
    enabled+=(talky-app.target)
    jobs talky-support-jobs
    if [[ "$TALKY_SINGLETON" == yes ]]; then
        units+=(talky-migrate.service talky-voice-worker.service)
        enabled+=(talky-voice-worker.service)
        jobs talky-cleanup talky-model-catalog
        if [[ "${TALKY_MEDIA_MIGRATED:-no}" == yes ]]; then
            jobs talky-recording-discrepancy
        fi
    fi
fi
if has_role sip; then
    units+=(talky-trunk-status.service)
    enabled+=(talky-trunk-status.service)
    jobs talky-asterisk-reconcile talky-edge-inventory talky-transfer-cleanup
    # This unit places a real call. Require a separate operator decision.
    if [[ "${TALKY_ENABLE_SYNTHETIC:-no}" == yes ]]; then
        jobs talky-inbound-synthetic
    fi
fi
if has_role db; then
    jobs talky-db-backup talklee-db-backup-health talklee-db-basebackup talklee-db-monitor
    if [[ "${TALKY_WAL_OFFHOST:-no}" == yes ]]; then
        jobs talky-wal-publish
    fi
fi
