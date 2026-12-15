# shellcheck shell=sh
# Load this server's role settings. Source it, do not run it:
#
#     . /path/to/backend/deploy/roles/load-role.sh || exit 1
#
# Reads /etc/talky/role.env, or the file named in TALKY_ROLE_FILE. When that
# file is absent, every setting takes today's single-server default:
# TALKY_SERVER_ROLES=all, TALKY_DEPS_MODE=docker, TALKY_SINGLETON=yes,
# TALKY_SERVER_NAME=<host name>, and the others empty. The file is the only
# source: values already in the environment are replaced. An empty value means
# the default. The settings and their defaults are listed in role.env.example.
#
# Refuses (one line on stderr, return 1) a role outside all app sip db edge,
# "all" combined with another role, TALKY_DEPS_MODE outside docker network,
# TALKY_SINGLETON outside yes no, and any line that is not a TALKY_ setting.
# It never prints a value. Plain POSIX sh, safe under "set -eu" in bash or dash.
# On success it exports the settings and TALKY_ROLE_FILE (the path it read).

TALKY_ROLE_FILE=${TALKY_ROLE_FILE:-/etc/talky/role.env}

TALKY_SERVER_NAME=
TALKY_SERVER_ROLES=
TALKY_SINGLETON=
TALKY_PRIVATE_IP=
TALKY_APP_PEERS=
TALKY_LB_SOURCE_CIDR=
TALKY_DEPS_MODE=
TALKY_HA_VIPS=
TALKY_PATRONI_URLS=
TALKY_ROLE_TOPOLOGY=

_talky_role_error=
_talky_role_extra=
if [ -e "$TALKY_ROLE_FILE" ] && [ ! -f "$TALKY_ROLE_FILE" ]; then
    _talky_role_error="$TALKY_ROLE_FILE is not a regular file"
elif [ -f "$TALKY_ROLE_FILE" ] && [ ! -r "$TALKY_ROLE_FILE" ]; then
    _talky_role_error="cannot read $TALKY_ROLE_FILE"
elif [ -f "$TALKY_ROLE_FILE" ]; then
    _talky_role_n=0
    while IFS= read -r _talky_role_line || [ -n "$_talky_role_line" ]; do
        _talky_role_n=$((_talky_role_n + 1))
        # Trim surrounding white space (this also drops a CR of CRLF files).
        _talky_role_line=${_talky_role_line#"${_talky_role_line%%[![:space:]]*}"}
        _talky_role_line=${_talky_role_line%"${_talky_role_line##*[![:space:]]}"}
        case $_talky_role_line in
            '' | '#'*) continue ;;
            *=*) ;;
            *)
                _talky_role_error="$TALKY_ROLE_FILE line $_talky_role_n: expected NAME=value"
                break
                ;;
        esac
        _talky_role_name=${_talky_role_line%%=*}
        _talky_role_value=${_talky_role_line#*=}
        # Order matters: refuse odd characters and the bare prefix first, then
        # accept TALKY_*, then refuse everything else.
        case $_talky_role_name in
            TALKY_ | TALKY_ROLE_FILE | *[!ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_]*) _talky_role_ok=no ;;
            TALKY_*) _talky_role_ok=yes ;;
            *) _talky_role_ok=no ;;
        esac
        if [ "$_talky_role_ok" = no ]; then
            _talky_role_error="$TALKY_ROLE_FILE line $_talky_role_n: only TALKY_ settings belong here"
            break
        fi
        case $_talky_role_value in
            \"*\") _talky_role_value=${_talky_role_value#\"}; _talky_role_value=${_talky_role_value%\"} ;;
            \'*\') _talky_role_value=${_talky_role_value#\'}; _talky_role_value=${_talky_role_value%\'} ;;
        esac
        # The name is checked above (TALKY_ and A-Z 0-9 _ only), so eval assigns
        # the value as plain text and never runs it.
        eval "$_talky_role_name=\$_talky_role_value"
        _talky_role_extra="$_talky_role_extra $_talky_role_name"
    done < "$TALKY_ROLE_FILE"
fi

if [ -z "$_talky_role_error" ]; then
    [ -n "$TALKY_SERVER_ROLES" ] || TALKY_SERVER_ROLES=all
    [ -n "$TALKY_SINGLETON" ] || TALKY_SINGLETON=yes
    [ -n "$TALKY_DEPS_MODE" ] || TALKY_DEPS_MODE=docker
    [ -n "$TALKY_SERVER_NAME" ] || TALKY_SERVER_NAME=$(uname -n 2>/dev/null || true)

    case $TALKY_SERVER_ROLES in
        *[!a-z,\ ]*) _talky_role_error="TALKY_SERVER_ROLES holds a role outside: all app sip db edge" ;;
    esac
fi
if [ -z "$_talky_role_error" ]; then
    _talky_role_list=
    _talky_role_count=0
    _talky_role_all=no
    for _talky_role_word in $(printf '%s\n' "$TALKY_SERVER_ROLES" | tr ',' ' '); do
        case $_talky_role_word in
            all) _talky_role_all=yes ;;
            app | sip | db | edge) ;;
            *) _talky_role_error="TALKY_SERVER_ROLES holds a role outside: all app sip db edge" ;;
        esac
        _talky_role_count=$((_talky_role_count + 1))
        _talky_role_list="$_talky_role_list${_talky_role_list:+ }$_talky_role_word"
    done
    if [ -z "$_talky_role_error" ]; then
        if [ "$_talky_role_count" -eq 0 ]; then
            _talky_role_error="TALKY_SERVER_ROLES names no role"
        elif [ "$_talky_role_all" = yes ] && [ "$_talky_role_count" -gt 1 ]; then
            _talky_role_error="TALKY_SERVER_ROLES: all cannot be combined with another role"
        else
            TALKY_SERVER_ROLES=$_talky_role_list
        fi
    fi
fi
if [ -z "$_talky_role_error" ]; then
    case $TALKY_DEPS_MODE in
        docker | network) ;;
        *) _talky_role_error="TALKY_DEPS_MODE must be docker or network" ;;
    esac
fi
if [ -z "$_talky_role_error" ]; then
    case $TALKY_SINGLETON in
        yes | no) ;;
        *) _talky_role_error="TALKY_SINGLETON must be yes or no" ;;
    esac
fi

if [ -n "$_talky_role_error" ]; then
    printf 'load-role: refused: %s\n' "$_talky_role_error" >&2
    unset _talky_role_error _talky_role_extra _talky_role_n _talky_role_line _talky_role_name \
        _talky_role_value _talky_role_list _talky_role_count _talky_role_all _talky_role_word _talky_role_ok
    return 1 2>/dev/null || exit 1
fi

export TALKY_ROLE_FILE TALKY_SERVER_NAME TALKY_SERVER_ROLES TALKY_SINGLETON TALKY_PRIVATE_IP \
    TALKY_APP_PEERS TALKY_LB_SOURCE_CIDR TALKY_DEPS_MODE TALKY_HA_VIPS TALKY_PATRONI_URLS \
    TALKY_ROLE_TOPOLOGY
for _talky_role_name in $_talky_role_extra; do
    export "${_talky_role_name?}"
done
unset _talky_role_error _talky_role_extra _talky_role_n _talky_role_line _talky_role_name \
    _talky_role_value _talky_role_list _talky_role_count _talky_role_all _talky_role_word _talky_role_ok
