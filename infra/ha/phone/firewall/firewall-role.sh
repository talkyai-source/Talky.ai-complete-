#!/usr/bin/env bash
# infra/ha/phone/firewall/firewall-role.sh
# ============================================================
# Firewall (ufw) of ONE new server of the HA layout, by its role.
#
#   firewall-role.sh --role <edge|sip|app|db> --values <file> --dry-run
#   sudo firewall-role.sh --role <edge|sip|app|db> --values <file>
#   sudo firewall-role.sh --confirm
#
# <file> is this server's values file, rendered from firewall-values.env.tmpl
# with infra/ha/render.py --node <name>. Incoming traffic that the role's table
# does not list is dropped; outgoing traffic stays allowed, as on today's
# server. The tables are in README.md beside this script.
#
# Checked first, in every mode:
#   * the role file (/etc/talky/role.env, or the file named in TALKY_ROLE_FILE)
#     must exist and must not name the role "all". Today's single server has
#     no role file, so this script never changes its firewall; that server
#     keeps scripts/firewall-setup.sh.
#   * outside --dry-run, the role file must name exactly the --role given.
#   * the values file must be for a server of that role.
#
# --dry-run prints every rule, one per line, in the order a real run applies
# them, and changes nothing: it needs no root and runs no firewall tool.
# "ufw ..." lines are ufw commands. "before.rules ..." lines go into ufw's
# before.rules, ahead of ufw's own accepts, so they also hold for connections
# that were already open (VRRP from the peer, the per-source SIP cap and the
# carrier-only checks at the edge).
#
# A real run follows today's single-server script: it saves the current
# rules, arms an automatic roll-back (ufw is disabled after three minutes),
# rebuilds the rules and enables ufw. Check a NEW SSH session and the role's
# traffic, then cancel the roll-back with --confirm.
#
# Exit codes: 0 done, 1 refused, 2 bad command line.
# ============================================================
set -Eeuo pipefail

SCRIPT_DIR=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
LOAD_ROLE_SH="$SCRIPT_DIR/../../../../backend/deploy/roles/load-role.sh"
ROLLBACK_UNIT=talky-firewall-rollback
ROLLBACK_SECONDS=180
BLOCK_BEGIN='# BEGIN TALKY ROLE FIREWALL'
BLOCK_END='# END TALKY ROLE FIREWALL'
# An internet source (carrier, admin range) may not be wider than this prefix.
MIN_PUBLIC_PREFIX=16
USAGE='usage: firewall-role.sh --role <edge|sip|app|db> --values <file> [--dry-run] | --confirm'

PRIVATE_NAMES=(
  FW_NODE_PRIVATE_IP FW_PEER_PRIVATE_IP
  FW_EDGE1_PRIVATE_IP FW_EDGE2_PRIVATE_IP FW_EDGE_PRIVATE_VIP
  FW_SIP1_PRIVATE_IP FW_SIP2_PRIVATE_IP FW_ACTIVE_ASTERISK_IP
  FW_APP1_PRIVATE_IP FW_APP2_PRIVATE_IP FW_DB1_PRIVATE_IP FW_DB2_PRIVATE_IP
)
PORT_NAMES=(
  FW_SSH_PORT FW_SIP_PORT FW_EDGE_MI_PORT FW_ARI_PORT FW_HTTPS_PORT
  FW_APP_CALL_PRIVATE_PORT FW_APP_LB_HEALTH_PORT FW_POSTGRES_PORT FW_PATRONI_PORT
  FW_REDIS_PORT FW_SENTINEL_PORT FW_ETCD_CLIENT_PORT FW_ETCD_PEER_PORT
)
RANGE_NAMES=(FW_EDGE_RTP_PORTS FW_ASTERISK_RTP_PORTS FW_GATEWAY_RTP_PORTS)
OTHER_NAMES=(
  FW_NODE_NAME FW_PUBLIC_INTERFACE FW_PRIVATE_INTERFACE FW_ADMIN_SOURCE_CIDR
  FW_LB_SOURCE_CIDR FW_QUORUM_WITNESS_NODE FW_CARRIER_SIP_SOURCES
  FW_CARRIER_MEDIA_SOURCES FW_SIP_RATE FW_SIP_BURST
)
ALL_NAMES=("${OTHER_NAMES[@]}" "${PRIVATE_NAMES[@]}" "${PORT_NAMES[@]}" "${RANGE_NAMES[@]}")

die() { printf 'firewall-role: refused: %s\n' "$*" >&2; exit 1; }
usage_error() { printf 'firewall-role: %s\n%s\n' "$*" "$USAGE" >&2; exit 2; }
info() { printf 'firewall-role: %s\n' "$*" >&2; }

# ── address helpers (IPv4; no leading zeros, so no octal surprises) ──────
# parse_ipv4 <text>: sets IPV4_INT.
parse_ipv4() {
  [[ $1 =~ ^([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})\.([0-9]{1,3})$ ]] || return 1
  local octet value=0
  for octet in "${BASH_REMATCH[@]:1:4}"; do
    [[ $octet == 0 || $octet != 0* ]] || return 1
    (( octet <= 255 )) || return 1
    value=$(( (value << 8) | octet ))
  done
  IPV4_INT=$value
}
# mask_of <prefix length>: sets MASK_INT.
mask_of() { MASK_INT=$(( $1 == 0 ? 0 : (0xFFFFFFFF << (32 - $1)) & 0xFFFFFFFF )); }
# parse_net <a.b.c.d[/len]>: sets NET_INT and NET_LEN; host bits must be zero.
parse_net() {
  local address=${1%/*} len=32
  if [[ $1 == */* ]]; then
    len=${1##*/}
    [[ $len =~ ^(0|[1-9][0-9]?)$ ]] && (( len <= 32 )) || return 1
  fi
  parse_ipv4 "$address" || return 1
  mask_of "$len"
  (( (IPV4_INT & ~MASK_INT & 0xFFFFFFFF) == 0 )) || return 1
  NET_INT=$IPV4_INT
  NET_LEN=$len
}
# inside <address int> <network int> <len>
inside() { mask_of "$3"; (( ($1 & MASK_INT) == $2 )); }
# in_blocks <network int> <len> <block>...: the network lies within one block.
in_blocks() {
  local net=$1 len=$2 block
  shift 2
  for block in "$@"; do
    parse_net "$block"
    if (( len >= NET_LEN )) && inside "$net" "$NET_INT" "$NET_LEN"; then return 0; fi
  done
  return 1
}
RFC1918=(10.0.0.0/8 172.16.0.0/12 192.168.0.0/16)
NOT_INTERNET=("${RFC1918[@]}" 0.0.0.0/8 100.64.0.0/10 127.0.0.0/8 169.254.0.0/16 224.0.0.0/3)

# ── values file ──────────────────────────────────────────────────────────
declare -A VALUE=()
read_values() {
  local file=$1 line name value known k n=0
  [[ -f $file ]] || die "values file not found: $file"
  while IFS= read -r line || [[ -n $line ]]; do
    n=$((n + 1))
    line=${line%$'\r'}
    line=${line#"${line%%[![:space:]]*}"}
    line=${line%"${line##*[![:space:]]}"}
    [[ -z $line || $line == '#'* ]] && continue
    [[ $line == *=* ]] || die "$file line $n: expected NAME=value"
    name=${line%%=*}
    value=${line#*=}
    known=no
    for k in "${ALL_NAMES[@]}"; do [[ $name == "$k" ]] && known=yes; done
    [[ $known == yes ]] || die "$file line $n: not a firewall value name"
    [[ -z ${VALUE[$name]+set} ]] || die "$file line $n: $name is given twice"
    VALUE[$name]=$value
  done < "$file"
  for name in "${ALL_NAMES[@]}"; do
    [[ -n ${VALUE[$name]:-} ]] || die "$file: $name is missing or empty"
    printf -v "$name" '%s' "${VALUE[$name]}"
  done
}

check_values() {
  local name number peer own_name peer_name witness_name
  for name in "${PRIVATE_NAMES[@]}"; do
    parse_ipv4 "${!name}" && in_blocks "$IPV4_INT" 32 "${RFC1918[@]}" \
      || die "$VALUES: $name must be a private (RFC 1918) IPv4 address"
  done
  for name in "${PORT_NAMES[@]}"; do
    [[ ${!name} =~ ^[1-9][0-9]{0,4}$ ]] && (( ${!name} <= 65535 )) \
      || die "$VALUES: $name must be a port from 1 to 65535"
  done
  for name in "${RANGE_NAMES[@]}"; do
    [[ ${!name} =~ ^([1-9][0-9]{0,4}):([1-9][0-9]{0,4})$ ]] \
      && (( BASH_REMATCH[1] < BASH_REMATCH[2] && BASH_REMATCH[2] <= 65535 )) \
      || die "$VALUES: $name must be a port range low:high within 1-65535"
  done
  for name in FW_SIP_RATE FW_SIP_BURST; do
    [[ ${!name} =~ ^[1-9][0-9]{0,5}$ ]] || die "$VALUES: $name must be a positive whole number"
  done
  for name in FW_PUBLIC_INTERFACE FW_PRIVATE_INTERFACE; do
    [[ ${!name} =~ ^[A-Za-z0-9][A-Za-z0-9._-]{0,14}$ ]] || die "$VALUES: $name is not an interface name"
  done
  [[ $FW_PUBLIC_INTERFACE != "$FW_PRIVATE_INTERFACE" ]] || die "$VALUES: the public and private interfaces must differ"
  parse_net "$FW_LB_SOURCE_CIDR" && in_blocks "$NET_INT" "$NET_LEN" "${RFC1918[@]}" \
    || die "$VALUES: FW_LB_SOURCE_CIDR must be a private (RFC 1918) network with host bits zero"
  parse_net "$FW_ADMIN_SOURCE_CIDR" && (( NET_LEN >= MIN_PUBLIC_PREFIX )) \
    || die "$VALUES: FW_ADMIN_SOURCE_CIDR must be an IPv4 network no wider than /$MIN_PUBLIC_PREFIX, host bits zero"

  case $FW_NODE_NAME in
    edge1 | edge2 | sip1 | sip2 | app1 | app2 | db1 | db2) ;;
    *) die "$VALUES: FW_NODE_NAME must be one of edge1 edge2 sip1 sip2 app1 app2 db1 db2" ;;
  esac
  NODE_ROLE=${FW_NODE_NAME%[12]}
  [[ $NODE_ROLE == "$ROLE" ]] || die "$VALUES is for $FW_NODE_NAME, a server of role $NODE_ROLE, not $ROLE"
  number=${FW_NODE_NAME: -1}
  peer=$NODE_ROLE$((3 - number))
  own_name=FW_${FW_NODE_NAME^^}_PRIVATE_IP
  peer_name=FW_${peer^^}_PRIVATE_IP
  [[ $FW_NODE_PRIVATE_IP == "${!own_name}" && $FW_PEER_PRIVATE_IP == "${!peer_name}" ]] \
    || die "$VALUES: FW_NODE_PRIVATE_IP and FW_PEER_PRIVATE_IP do not match $FW_NODE_NAME and $peer"
  case $FW_QUORUM_WITNESS_NODE in
    app1 | app2) ;;
    *) die "$VALUES: FW_QUORUM_WITNESS_NODE must be app1 or app2" ;;
  esac
  witness_name=FW_${FW_QUORUM_WITNESS_NODE^^}_PRIVATE_IP
  WITNESS_IP=${!witness_name}

  read_sources FW_CARRIER_SIP_SOURCES
  CARRIER_SIP=("${SOURCES[@]}")
  read_sources FW_CARRIER_MEDIA_SOURCES
  CARRIER_MEDIA=("${SOURCES[@]}")
}

# read_sources <name>: sets SOURCES to the internet sources the list holds.
read_sources() {
  local name=$1 item items
  read -r -a items <<< "${!name//,/ }"
  SOURCES=()
  for item in ${items[@]+"${items[@]}"}; do
    parse_net "$item" || die "$VALUES: $name: an entry is not an IPv4 address or network with host bits zero"
    (( NET_LEN >= MIN_PUBLIC_PREFIX )) || die "$VALUES: $name: an entry is wider than /$MIN_PUBLIC_PREFIX"
    ! in_blocks "$NET_INT" "$NET_LEN" "${NOT_INTERNET[@]}" || die "$VALUES: $name: an entry is not an internet address"
    SOURCES+=("$item")
  done
  (( ${#SOURCES[@]} > 0 )) || die "$VALUES: $name lists no address"
}

# ── the rules ────────────────────────────────────────────────────────────
BEFORE_RULES=()
UFW_RULES=()
before() { BEFORE_RULES+=("-A ufw-before-input $*"); }
# allow_in <interface or -> <proto> <port or low:high> <comment> <source>...
allow_in() {
  local on=$1 proto=$2 port=$3 comment=$4 source
  shift 4
  for source in "$@"; do
    if [[ $on == - ]]; then
      UFW_RULES+=("allow in proto $proto from $source to any port $port comment $comment")
    else
      UFW_RULES+=("allow in on $on proto $proto from $source to any port $port comment $comment")
    fi
  done
}
# carrier_only <proto> <port or low:high> <source>...: on the public interface,
# accept the listed sources and drop everyone else, open connections included.
carrier_only() {
  local proto=$1 port=$2 source
  shift 2
  for source in "$@"; do
    before "-i $FW_PUBLIC_INTERFACE -p $proto -s $source --dport $port -j ACCEPT"
  done
  before "-i $FW_PUBLIC_INTERFACE -p $proto --dport $port -j DROP"
}

build_rules() {
  local priv=$FW_PRIVATE_INTERFACE pub=$FW_PUBLIC_INTERFACE
  local sip_side=("$FW_SIP1_PRIVATE_IP" "$FW_SIP2_PRIVATE_IP" "$FW_ACTIVE_ASTERISK_IP")
  local edge_side=("$FW_EDGE1_PRIVATE_IP" "$FW_EDGE2_PRIVATE_IP" "$FW_EDGE_PRIVATE_VIP")
  local sips=("$FW_SIP1_PRIVATE_IP" "$FW_SIP2_PRIVATE_IP")
  local apps=("$FW_APP1_PRIVATE_IP" "$FW_APP2_PRIVATE_IP")
  local dbs=("$FW_DB1_PRIVATE_IP" "$FW_DB2_PRIVATE_IP")

  # VRRP (protocol 112, unicast on the private network) from the pair's peer only.
  case $ROLE in
    edge | sip) before "-i $priv -p 112 -s $FW_PEER_PRIVATE_IP -d $FW_NODE_PRIVATE_IP -j ACCEPT" ;;
  esac
  if [[ $ROLE == edge ]]; then
    # Today's per-source SIP flood cap, word for word.
    before "-p udp --dport $FW_SIP_PORT -m hashlimit --hashlimit-above $FW_SIP_RATE/second --hashlimit-burst $FW_SIP_BURST --hashlimit-mode srcip --hashlimit-name talky_sip --hashlimit-htable-expire 10000 -j DROP"
    carrier_only udp "$FW_SIP_PORT" "${CARRIER_SIP[@]}"
    carrier_only tcp "$FW_SIP_PORT" "${CARRIER_SIP[@]}"
    carrier_only udp "$FW_EDGE_RTP_PORTS" "${CARRIER_MEDIA[@]}"
  fi

  # SSH is in place before the default-deny policy is chosen.
  allow_in - tcp "$FW_SSH_PORT" talky-admin-ssh "$FW_ADMIN_SOURCE_CIDR"
  UFW_RULES+=("default deny incoming" "default allow outgoing")
  case $ROLE in
    edge)
      allow_in "$pub" udp "$FW_SIP_PORT" talky-edge-sip-from-carrier "${CARRIER_SIP[@]}"
      allow_in "$pub" tcp "$FW_SIP_PORT" talky-edge-sip-from-carrier "${CARRIER_SIP[@]}"
      allow_in "$pub" udp "$FW_EDGE_RTP_PORTS" talky-edge-rtp-from-carrier "${CARRIER_MEDIA[@]}"
      allow_in "$priv" tcp "$FW_SIP_PORT" talky-edge-sip-from-sip "${sip_side[@]}"
      allow_in "$priv" udp "$FW_EDGE_RTP_PORTS" talky-edge-rtp-from-sip "${sip_side[@]}"
      # OpenSIPS proto_bin uses a TCP connection between the private peers.
      allow_in "$priv" tcp 5566 talky-edge-cluster "$FW_PEER_PRIVATE_IP"
      allow_in "$priv" tcp "$FW_EDGE_MI_PORT" talky-edge-mi-from-sip "${sips[@]}"
      ;;
    sip)
      allow_in "$priv" tcp "$FW_SIP_PORT" talky-sip-sip-from-edge "${edge_side[@]}"
      allow_in "$priv" udp "$FW_ASTERISK_RTP_PORTS" talky-sip-rtp-from-edge "${edge_side[@]}"
      allow_in "$priv" tcp "$FW_ARI_PORT" talky-sip-ari-from-app "${apps[@]}"
      allow_in "$priv" udp "$FW_ASTERISK_RTP_PORTS" talky-sip-rtp-from-app "${apps[@]}"
      ;;
    app)
      allow_in "$priv" tcp "$FW_HTTPS_PORT" talky-app-https-from-lb "$FW_LB_SOURCE_CIDR"
      allow_in "$priv" tcp "$FW_APP_LB_HEALTH_PORT" talky-app-health-from-lb "$FW_LB_SOURCE_CIDR"
      allow_in "$priv" tcp "$FW_APP_CALL_PRIVATE_PORT" talky-app-calls-from-peer "$FW_PEER_PRIVATE_IP"
      allow_in "$priv" udp "$FW_GATEWAY_RTP_PORTS" talky-app-rtp-from-sip "${sip_side[@]}"
      if [[ $FW_NODE_NAME == "$FW_QUORUM_WITNESS_NODE" ]]; then
        allow_in "$priv" tcp "$FW_ETCD_CLIENT_PORT" talky-witness-etcd-client "${dbs[@]}"
        allow_in "$priv" tcp "$FW_ETCD_PEER_PORT" talky-witness-etcd-peer "${dbs[@]}"
        allow_in "$priv" tcp "$FW_SENTINEL_PORT" talky-witness-sentinel "${dbs[@]}"
      fi
      ;;
    db)
      allow_in "$priv" tcp "$FW_POSTGRES_PORT" talky-db-postgres "${apps[@]}" "${sips[@]}" "$FW_PEER_PRIVATE_IP"
      allow_in "$priv" tcp "$FW_PATRONI_PORT" talky-db-patroni "${apps[@]}" "${sips[@]}" "$FW_PEER_PRIVATE_IP"
      allow_in "$priv" tcp "$FW_REDIS_PORT" talky-db-redis "${apps[@]}" "${sips[@]}" "$FW_PEER_PRIVATE_IP"
      allow_in "$priv" tcp "$FW_SENTINEL_PORT" talky-db-sentinel "$FW_PEER_PRIVATE_IP" "$WITNESS_IP"
      allow_in "$priv" tcp "$FW_ETCD_CLIENT_PORT" talky-db-etcd-client "$FW_PEER_PRIVATE_IP"
      allow_in "$priv" tcp "$FW_ETCD_PEER_PORT" talky-db-etcd-peer "$FW_PEER_PRIVATE_IP" "$WITNESS_IP"
      ;;
  esac
}

print_rules() {
  local rule
  for rule in ${BEFORE_RULES[@]+"${BEFORE_RULES[@]}"}; do printf 'before.rules %s\n' "$rule"; done
  for rule in "${UFW_RULES[@]}"; do printf 'ufw %s\n' "$rule"; done
}

# ── a real run (root, on the server itself) ──────────────────────────────
write_before_block() {
  local file=$1 block
  sed -i "/^$BLOCK_BEGIN\$/,/^$BLOCK_END\$/d" "$file"
  (( ${#BEFORE_RULES[@]} > 0 )) || return 0
  block=$(printf '%s\n' "$BLOCK_BEGIN" "${BEFORE_RULES[@]}" "$BLOCK_END")
  TALKY_FIREWALL_BLOCK=$block awk '
    !done && $1 == "-A" && $2 == "ufw-before-input" { print ENVIRON["TALKY_FIREWALL_BLOCK"]; done = 1 }
    { print }
    END { if (!done) exit 1 }
  ' "$file" > "$file.talky-new"
  cat "$file.talky-new" > "$file"
  rm -f -- "$file.talky-new"
}

apply_rules() {
  local tool mode addresses client admin_net admin_len rule words status
  local ufw_dir=${UFW_CONFIG_DIR:-/etc/ufw}
  local rules_file="$ufw_dir/before.rules"
  [[ $EUID -eq 0 ]] || die "must run as root (or use --dry-run)"
  for tool in ufw systemd-run systemctl ip awk sed stat; do
    command -v "$tool" >/dev/null || die "required tool missing: $tool"
  done
  [[ -f $VALUES && ! -L $VALUES ]] || die "values file must be a regular file, not a link"
  [[ $(stat -c %u -- "$VALUES") == 0 ]] || die "values file must be owned by root"
  mode=$(stat -c %a -- "$VALUES")
  (( (8#$mode & 8#022) == 0 )) || die "values file must not be writable by group or others"
  addresses=$(ip -o -4 addr show dev "$FW_PRIVATE_INTERFACE" 2>/dev/null || true)
  [[ $addresses == *" $FW_NODE_PRIVATE_IP/"* ]] \
    || die "$FW_NODE_NAME's private address is not on $FW_PRIVATE_INTERFACE: wrong values file for this server"
  if [[ $ROLE == edge ]]; then
    ip link show dev "$FW_PUBLIC_INTERFACE" >/dev/null 2>&1 || die "public interface $FW_PUBLIC_INTERFACE not found"
  fi
  # Best effort: a session that sudo stripped of SSH_CLIENT is not checked here.
  if [[ -n ${SSH_CLIENT:-} ]]; then
    client=${SSH_CLIENT%% *}
    parse_net "$FW_ADMIN_SOURCE_CIDR"
    admin_net=$NET_INT
    admin_len=$NET_LEN
    parse_ipv4 "$client" && inside "$IPV4_INT" "$admin_net" "$admin_len" \
      || die "this SSH session does not come from FW_ADMIN_SOURCE_CIDR: the new rules would lock it out"
  fi
  [[ -f $rules_file ]] && grep -q '^-A ufw-before-input ' "$rules_file" \
    || die "missing ufw before-input chain: $rules_file"
  ! systemctl is-active --quiet "$ROLLBACK_UNIT.timer" || die "a firewall change is already awaiting confirmation"

  # The reset wipes every rule, so keep a copy.
  local backup
  backup="${UFW_BACKUP_DIR:-/root}/ufw-rules-before-$(date -u +%Y%m%dT%H%M%SZ).txt"
  (umask 077; ufw status numbered > "$backup" 2>&1)
  cp -a "$ufw_dir" "${backup%.txt}.d"
  info "saved the current ufw rules to $backup"

  # Arm the roll-back before anything changes; it disables ufw unless confirmed.
  systemd-run --unit="$ROLLBACK_UNIT" --on-active="${ROLLBACK_SECONDS}s" \
    --timer-property=RemainAfterElapse=no --collect "$(command -v ufw)" --force disable
  trap 'ufw --force disable >/dev/null 2>&1 || true' ERR
  info "disabling ufw while the $ROLE rules are built"
  ufw --force disable
  ufw --force reset
  write_before_block "$rules_file"
  for rule in "${UFW_RULES[@]}"; do
    read -r -a words <<< "$rule"
    ufw "${words[@]}"
  done
  ufw --force enable
  trap - ERR
  status=$(ufw status verbose)
  printf '%s\n' "$status"
  info "firewall for role $ROLE set on $FW_NODE_NAME; AUTOMATIC DISABLE IN THREE MINUTES unless confirmed."
  info "check a NEW SSH session and this role's traffic, then run: sudo $0 --confirm"
}

confirm() {
  local status
  [[ $EUID -eq 0 ]] || die "--confirm must run as root"
  systemctl is-active --quiet "$ROLLBACK_UNIT.timer" || die "no firewall change is awaiting confirmation"
  status=$(ufw status)
  [[ $status == *'Status: active'* ]] || die "ufw is not active (the automatic roll-back may already have run)"
  systemctl stop "$ROLLBACK_UNIT.timer"
  info "firewall confirmed; the automatic roll-back is cancelled"
}

# ── main ─────────────────────────────────────────────────────────────────
ROLE=
VALUES=
DRY_RUN=no
CONFIRM=no
while (( $# > 0 )); do
  case $1 in
    --role) (( $# >= 2 )) || usage_error "--role needs a value"; ROLE=$2; shift 2 ;;
    --values) (( $# >= 2 )) || usage_error "--values needs a file"; VALUES=$2; shift 2 ;;
    --dry-run) DRY_RUN=yes; shift ;;
    --confirm) CONFIRM=yes; shift ;;
    -h | --help) printf '%s\n' "$USAGE"; exit 0 ;;
    *) usage_error "unknown argument: $1" ;;
  esac
done
if [[ $CONFIRM == yes ]]; then
  [[ -z $ROLE && -z $VALUES && $DRY_RUN == no ]] || usage_error "--confirm takes no other option"
else
  case $ROLE in
    edge | sip | app | db) ;;
    '') usage_error "--role is required" ;;
    *) usage_error "--role must be one of: edge sip app db" ;;
  esac
  [[ -n $VALUES ]] || usage_error "--values is required"
fi

ROLE_FILE=${TALKY_ROLE_FILE:-/etc/talky/role.env}
[[ -f $ROLE_FILE ]] \
  || die "no role file at $ROLE_FILE: this is not a server of the HA layout (today's single server has none); its firewall stays with scripts/firewall-setup.sh"
[[ -f $LOAD_ROLE_SH ]] || die "role settings loader not found: $LOAD_ROLE_SH"
export TALKY_ROLE_FILE=$ROLE_FILE
# shellcheck source=../../../../backend/deploy/roles/load-role.sh
. "$LOAD_ROLE_SH" || die "the role file was refused (see the line above)"
[[ $TALKY_SERVER_ROLES != all ]] \
  || die "the role file names the role all (today's single server); this script only sets servers of the HA layout"

if [[ $CONFIRM == yes ]]; then
  confirm
  exit 0
fi
if [[ $DRY_RUN == no && $TALKY_SERVER_ROLES != "$ROLE" ]]; then
  die "--role $ROLE does not match this server's role settings ($TALKY_SERVER_ROLES); one dedicated role per server"
fi

read_values "$VALUES"
check_values
build_rules
if [[ $DRY_RUN == yes ]]; then
  print_rules
  info "dry run for $FW_NODE_NAME (role $ROLE): $(( ${#BEFORE_RULES[@]} + ${#UFW_RULES[@]} )) rules printed; nothing was changed"
  exit 0
fi
apply_rules
