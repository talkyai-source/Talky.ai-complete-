#!/usr/bin/env bash
# systemd skips on status 1, but reports a failed condition on 255.
set -eu
rc=0
bash "$(dirname "$0")/../patroni_role_guard.sh" || rc=$?
if [[ "$rc" -le 1 ]]; then exit "$rc"; fi
exit 255
