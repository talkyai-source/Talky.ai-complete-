#!/usr/bin/env bash
# Run on an approved lab client or the interim host. Probe only its configured
# private health listener and the public test name through the load balancer.
set -euo pipefail
private="${TALKY_LAB_PRIVATE_IP:?configure one lab listener}"
port="${TALKY_LAB_HEALTH_PORT:-8030}"
name="${TALKY_LAB_PUBLIC_NAME:?configure the test DNS name}"
[[ "$private" =~ ^10(\.[0-9]{1,3}){3}$ && "$port" =~ ^[0-9]{1,5}$ ]]
[[ "$name" =~ ^[A-Za-z0-9][A-Za-z0-9.-]*\.[A-Za-z]+$ ]]
probe() {
    local status
    status="$(curl --noproxy '*' --silent --show-error --connect-timeout 3 --max-time 8 \
        --output /dev/null --write-out '%{http_code}' "$1")"
    [[ "$status" == 200 ]]
}
probe "http://$private:$port/health"
printf 'private health reachable\n'
probe "https://$name/health"
probe "https://$name/api/v1/healthz/deep"
printf 'load balancer health and dependencies reachable over TLS\n'
