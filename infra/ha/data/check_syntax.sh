#!/usr/bin/env bash
# Render every database-pair template for every server that uses it into a
# temporary folder, then run each program's own check when the program is
# installed here. A missing program prints "SKIPPED: <program> not installed".
# Exit 0 when nothing failed, 1 otherwise. Installs nothing; starts nothing
# that listens on a network address.
#
# Checks, when the program is present:
#   haproxy -c -f          each rendered HAProxy file
#   patroni --validate-config  each rendered Patroni file (it also checks the
#                          data and program folders, so run it on a DB server)
#   redis-server           a 3-second throw-away start of the db1 file, with a
#                          dummy include and ACL file, on a private unix socket
#   redis-sentinel         the same for the db1 Sentinel file (or
#                          redis-server --sentinel), master moved to loopback
#   PyYAML                 a YAML parse of the Patroni and etcd files
#   configparser           an INI parse of the PgBouncer file (always)
# etcd and PgBouncer have no syntax-check mode of their own.
#
# Optional environment:
#   INVENTORY  inventory folder or .env file (default: infra/ha/inventory.example)
#   RENDER_PY  the renderer (default: infra/ha/render.py)
#   PYTHON     a Python 3.9+ interpreter (default: python3, then python)
#   KEEP_DIR   write the rendered files here and keep them
set -u

here=$(cd "$(dirname "$0")" && pwd)
render_py=${RENDER_PY:-$here/../render.py}
inventory=${INVENTORY:-$here/../inventory.example}

# Each line: a template under this folder, then the servers that use it.
plan='
patroni/patroni.yml.tmpl db1 db2
etcd/etcd.conf.yml.tmpl db1 db2 app1
haproxy/haproxy-data.cfg.tmpl app1 app2 sip1 sip2
redis/redis.conf.tmpl db1 db2
redis/sentinel.conf.tmpl db1 db2 app1
pgbouncer/pgbouncer.ini.tmpl app1 app2 sip1 sip2
'

failed=0
ok() { printf 'OK: %s\n' "$*"; }
fail() { printf 'FAIL: %s\n' "$*"; failed=$((failed + 1)); }
skip() { printf 'SKIPPED: %s\n' "$*"; }
have() { command -v "$1" >/dev/null 2>&1; }
indent() { sed -n '1,15p' "$1" | sed 's/^/    /'; }

pick_python() {
    if [ -n "${PYTHON:-}" ]; then
        printf '%s\n' "$PYTHON"
        return 0
    fi
    for candidate in python3 python; do
        if have "$candidate" && "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 9))' >/dev/null 2>&1; then
            printf '%s\n' "$candidate"
            return 0
        fi
    done
    return 1
}

if ! py=$(pick_python); then
    printf 'FAIL: no Python 3.9 or newer found (set PYTHON)\n'
    exit 1
fi

if [ -n "${KEEP_DIR:-}" ]; then
    out=$KEEP_DIR
    mkdir -p "$out" || exit 1
else
    out=$(mktemp -d "${TMPDIR:-/tmp}/ha-data-check.XXXXXX") || exit 1
    trap 'rm -rf "$out"' EXIT
fi

# render <template> <node> <output> [--set NAME=VALUE ...]
render() {
    r_template=$1 r_node=$2 r_target=$3
    shift 3
    "$py" "$render_py" --inventory "$inventory" --node "$r_node" \
        --template "$here/$r_template" --out "$r_target" "$@" >/dev/null
}

# 1. Render every template for every server that uses it.
rendered=0
while read -r template nodes; do
    [ -n "$template" ] || continue
    for node in $nodes; do
        mkdir -p "$out/$node"
        if render "$template" "$node" "$out/$node/$(basename "$template" .tmpl)"; then
            rendered=$((rendered + 1))
        else
            fail "render $template for $node"
        fi
    done
done <<EOF
$plan
EOF
ok "rendered $rendered files"

# 2. YAML parse of the Patroni and etcd files.
if "$py" -c 'import yaml' >/dev/null 2>&1; then
    for f in "$out"/*/patroni.yml "$out"/*/etcd.conf.yml; do
        [ -f "$f" ] || continue
        if "$py" -c 'import sys, yaml; yaml.safe_load(open(sys.argv[1], encoding="utf-8"))' "$f" >"$out/yaml.log" 2>&1; then
            ok "YAML parse ${f#"$out"/}"
        else
            fail "YAML parse ${f#"$out"/}"
            indent "$out/yaml.log"
        fi
    done
else
    skip "PyYAML not installed (YAML parse of the Patroni and etcd files)"
fi

# 3. Patroni's own validation.
if have patroni; then
    for f in "$out"/*/patroni.yml; do
        if patroni --validate-config "$f" >"$out/patroni.log" 2>&1; then
            ok "patroni --validate-config ${f#"$out"/}"
        else
            fail "patroni --validate-config ${f#"$out"/}"
            indent "$out/patroni.log"
        fi
    done
else
    skip "patroni not installed"
fi

# 4. etcd has no syntax-check mode: the YAML parse above is all.
if have etcd; then
    skip "etcd has no syntax-check mode (YAML parse only)"
else
    skip "etcd not installed (and it has no syntax-check mode)"
fi

# 5. HAProxy's own check. The check user's password comes from the
#    environment on a real server; a dummy stands in here.
if have haproxy; then
    for f in "$out"/*/haproxy-data.cfg; do
        if TALKY_REDIS_CHECK_PASS=syntax-check-only haproxy -c -f "$f" >"$out/haproxy.log" 2>&1; then
            ok "haproxy -c ${f#"$out"/}"
        else
            fail "haproxy -c ${f#"$out"/}"
            indent "$out/haproxy.log"
        fi
    done
else
    skip "haproxy not installed"
fi

# 6. Redis and Sentinel: a throw-away start. A config error makes the program
#    exit at once; still running after 3 seconds means the file was accepted.
private_data_dir() {
    # Redis changes directory when it parses the file, before applying --dir.
    # Change only the disposable copy and fail if its expected directive changed.
    "$py" - "$1" <<'PY'
from pathlib import Path
import sys

path = Path(sys.argv[1])
lines = path.read_text(encoding="utf-8").splitlines()
locations = [i for i, line in enumerate(lines) if line.lower().split()[:1] == ["dir"]]
if len(locations) != 1 or lines[locations[0]] != "dir /var/lib/redis":
    sys.exit("Unexpected Redis data directory directive")
lines[locations[0]] = "dir ."
path.write_text("\n".join(lines) + "\n", encoding="utf-8")
PY
}

throwaway() { # throwaway <label> <command...>
    t_label=$1
    shift
    (cd -- "$t" && exec "$@") >"$out/$t_label.log" 2>&1 &
    t_pid=$!
    sleep 3
    if kill -0 "$t_pid" 2>/dev/null; then
        kill "$t_pid" 2>/dev/null
        wait "$t_pid" 2>/dev/null
        ok "$t_label accepted db1's file (ran 3 seconds)"
    else
        wait "$t_pid"
        fail "$t_label exited at start with code $?"
        indent "$out/$t_label.log"
    fi
}

# The dummy secrets files use the same lines the install step writes.
mkdir -p "$out/throwaway"
cat >"$out/throwaway/redis-accounts.acl.tmpl" <<'EOF'
user default reset on >syntax-check-only ~* &* +@all
user ${REDIS_CHECK_USER} reset on >syntax-check-only -@all +ping +info
EOF
cat >"$out/throwaway/sentinel-secrets.conf.tmpl" <<'EOF'
sentinel auth-pass ${REDIS_MASTER_NAME} syntax-check-only
requirepass syntax-check-only
sentinel sentinel-pass syntax-check-only
EOF

if have redis-server; then
    t=$(mktemp -d "$out/throwaway/run.XXXXXX") || exit 1
    # Same options for both: no TCP port, a unix socket in the temporary folder.
    local_only="--port 0 --supervised no --daemonize no"
    if printf '%s\n' 'masterauth syntax-check-only' >"$t/redis-secrets.conf" &&
        "$py" "$render_py" --inventory "$inventory" --template "$out/throwaway/redis-accounts.acl.tmpl" \
            --out "$t/redis-secrets.conf.acl" >/dev/null &&
        render redis/redis.conf.tmpl db1 "$t/redis.conf" --set REDIS_SECRETS_FILE=redis-secrets.conf &&
        private_data_dir "$t/redis.conf"; then
        # shellcheck disable=SC2086 # local_only is a list of options
        throwaway redis-server redis-server redis.conf $local_only \
            --unixsocket redis.sock --pidfile redis.pid
    else
        fail "render the throw-away Redis files"
    fi
    # The master address moves to loopback so the 3-second Sentinel reaches
    # for nothing outside this machine.
    if "$py" "$render_py" --inventory "$inventory" --template "$out/throwaway/sentinel-secrets.conf.tmpl" \
            --out "$t/sentinel-secrets.conf" >/dev/null &&
        render redis/sentinel.conf.tmpl db1 "$t/sentinel.conf" \
            --set SENTINEL_SECRETS_FILE=sentinel-secrets.conf --set DB1_PRIVATE_IP=127.0.0.1 &&
        private_data_dir "$t/sentinel.conf"; then
        if have redis-sentinel; then
            # shellcheck disable=SC2086
            throwaway redis-sentinel redis-sentinel sentinel.conf $local_only \
                --unixsocket sentinel.sock --pidfile sentinel.pid
        else
            # redis-sentinel is redis-server in Sentinel mode; the file must come first.
            # shellcheck disable=SC2086
            throwaway redis-sentinel redis-server sentinel.conf --sentinel $local_only \
                --unixsocket sentinel.sock --pidfile sentinel.pid
        fi
    else
        fail "render the throw-away Sentinel files"
    fi
else
    skip "redis-server not installed"
    skip "redis-sentinel not installed"
fi

# 7. PgBouncer has no syntax-check mode: an INI parse of each file.
for f in "$out"/*/pgbouncer.ini; do
    if "$py" -c 'import configparser, sys
c = configparser.ConfigParser()
c.read_file(open(sys.argv[1], encoding="utf-8"))
sys.exit(not (c.has_section("databases") and c.has_section("pgbouncer")))' "$f" >"$out/ini.log" 2>&1; then
        ok "INI parse ${f#"$out"/}"
    else
        fail "INI parse ${f#"$out"/}"
        indent "$out/ini.log"
    fi
done
if have pgbouncer; then
    skip "pgbouncer has no syntax-check mode (INI parse only)"
else
    skip "pgbouncer not installed"
fi

if [ "$failed" -eq 0 ]; then
    printf 'check_syntax: nothing failed\n'
    exit 0
fi
printf 'check_syntax: %s failed\n' "$failed"
exit 1
