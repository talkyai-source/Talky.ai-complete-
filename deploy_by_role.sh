#!/usr/bin/env bash
# Controller for the APP pair only. Passing --apply selects a real rollout.
set -euo pipefail
repo="$(cd "$(dirname "$0")" && pwd)"
if [[ -z "${TALKY_ROLE_TOPOLOGY:-}" ]]; then
    . "$repo/backend/deploy/roles/load-role.sh"
fi
exec "${PYTHON:-python3}" -I "$repo/backend/scripts/ha/role_deploy.py" \
    --topology "${TALKY_ROLE_TOPOLOGY:?provide the controller topology file}" "$@"
