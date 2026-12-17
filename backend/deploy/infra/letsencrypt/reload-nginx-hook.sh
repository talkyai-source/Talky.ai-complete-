#!/bin/sh
set -eu
if ! "${NGINX_BIN:-nginx}" -t >/dev/null 2>&1; then
    echo 'certificate renewal: nginx configuration test failed, reload skipped' >&2
    exit 1
fi
if ! "${SYSTEMCTL_BIN:-systemctl}" reload nginx >/dev/null 2>&1; then
    echo 'certificate renewal: nginx reload failed' >&2
    exit 1
fi
echo 'certificate renewal: nginx reloaded'
