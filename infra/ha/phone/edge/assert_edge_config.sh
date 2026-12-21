#!/bin/sh
# Start-up check for the SIP edge pair's installed (rendered) configuration.
#
# Run it before OpenSIPS and rtpengine start, for example as ExecStartPre=.
# It reads files only and changes nothing. Exit 0 when every check passes;
# 1 at the first failure, with one [ERROR] line; 2 on bad usage.
#
# Files, each overridable through the environment (to check copies elsewhere):
#   EDGE_OPENSIPS_CFG       /etc/opensips/opensips.cfg            (opensips-edge.cfg, static)
#   EDGE_DEFS_CFG           /etc/opensips/opensips-edge.defs.cfg  (rendered)
#   EDGE_DBTEXT_DIR         /etc/opensips/dbtext                  (dispatcher and address, rendered)
#   EDGE_RTPENGINE_CONF     /etc/rtpengine/rtpengine.conf         (rendered)
#   EDGE_DBTEXT_SCHEMA_DIR  /usr/share/opensips/dbtext/opensips   (the installed OpenSIPS's own
#                           table headers; compared when present)
set -eu

OPENSIPS_CFG=${EDGE_OPENSIPS_CFG:-/etc/opensips/opensips.cfg}
DEFS_CFG=${EDGE_DEFS_CFG:-/etc/opensips/opensips-edge.defs.cfg}
DBTEXT_DIR=${EDGE_DBTEXT_DIR:-/etc/opensips/dbtext}
RTPENGINE_CONF=${EDGE_RTPENGINE_CONF:-/etc/rtpengine/rtpengine.conf}
SCHEMA_DIR=${EDGE_DBTEXT_SCHEMA_DIR:-/usr/share/opensips/dbtext/opensips}
DISPATCHER_TABLE=$DBTEXT_DIR/dispatcher
ADDRESS_TABLE=$DBTEXT_DIR/address

if [ "$#" -ne 0 ]; then
  echo "usage: $0 (no arguments; the EDGE_* settings above choose the files)" >&2
  exit 2
fi

fail() {
  echo "[ERROR] $*" >&2
  exit 1
}

ok() {
  echo "[OK] $*"
}

# has_code FILE TEXT: TEXT appears on a line that is not a comment.
has_code() {
  grep -v '^[[:space:]]*#' "$1" | grep -Fq -- "$2"
}

# Shared awk helpers: IPv4 syntax, loopback, private ranges (RFC 1918, CGNAT).
AWK_IP='
function ipv4(s,   n, p, i) {
  n = split(s, p, ".")
  if (n != 4) return 0
  for (i = 1; i <= 4; i++) {
    if (p[i] !~ /^[0-9]+$/ || length(p[i]) > 3 || p[i] + 0 > 255) return 0
  }
  return 1
}
function octet(s, i,   p) { split(s, p, "."); return p[i] + 0 }
function loopback(s) { return s ~ /^127\./ || s == "::1" || s == "[::1]" || s == "localhost" }
function private_net(s,   a, b) {
  a = octet(s, 1); b = octet(s, 2)
  return a == 10 || (a == 172 && b >= 16 && b <= 31) || (a == 192 && b == 168) || (a == 100 && b >= 64 && b <= 127)
}
'

# 1. Every file is there.
for file in "$OPENSIPS_CFG" "$DEFS_CFG" "$DISPATCHER_TABLE" "$ADDRESS_TABLE" "$RTPENGINE_CONF"; do
  if [ ! -f "$file" ] || [ ! -r "$file" ]; then
    fail "missing or unreadable: $file"
  fi
done
ok "OpenSIPS, defs, dispatcher, allow-list and rtpengine files are present"

# 2. Nothing is left unrendered.
for file in "$OPENSIPS_CFG" "$DEFS_CFG" "$DISPATCHER_TABLE" "$ADDRESS_TABLE" "$RTPENGINE_CONF"; do
  line=$(grep -n -e '[$][{][A-Za-z_]' -e 'CHANGE_ME' "$file" | head -n 1 | cut -d: -f1)
  if [ -n "$line" ]; then
    fail "$file:$line: a template placeholder or CHANGE_ME is left; render the file with infra/ha/render.py"
  fi
done
ok "no placeholder is left"

# 3. OpenSIPS admits by the allow-list, not by the canary's loopback-only
#    source regex, includes the per-server file and forces no SRTP or DTLS.
for canary in 'OPENSIPS_CANARY' '$def(' '$si =~'; do
  if has_code "$OPENSIPS_CFG" "$canary"; then
    fail "$OPENSIPS_CFG admits by a source regex (the single-number canary's loopback-only admission), not by the allow-list"
  fi
done
for needed in 'loadmodule "permissions.so"' 'check_source_address(1)' 'check_source_address(2)'; do
  if ! has_code "$OPENSIPS_CFG" "$needed"; then
    fail "$OPENSIPS_CFG does not load or use the allow-list (missing: $needed)"
  fi
done
if ! grep -v '^[[:space:]]*#' "$OPENSIPS_CFG" | grep -Eq '^[[:space:]]*include_file[[:space:]]+"[^"]*/opensips-edge\.defs\.cfg"'; then
  fail "$OPENSIPS_CFG does not include opensips-edge.defs.cfg (the per-server sockets)"
fi
if ! has_code "$OPENSIPS_CFG" 'modparam("tm", "onreply_avp_mode", 1)'; then
  fail "reply routes need transaction AVPs for late offers"
fi
if ! awk '
  /^[[:space:]]*#/ { next }
  /rtpengine_(offer|answer)\(/ {
    if ($0 !~ / strict-source"/) bad=1
    if ($0 ~ /rtpengine_offer\(/) {
      if ($0 ~ /in-iface=pub out-iface=priv /) inbound++
      else if ($0 ~ /in-iface=priv out-iface=pub /) outbound++
      else bad=1
    } else answers++
  }
  END { exit (bad || !inbound || !outbound || !answers) }
' "$OPENSIPS_CFG"; then
  fail "check the media interface pair and strict-source on every offer and answer"
fi
for forced in 'RTP/SAVP' 'DTLS=passive' 'DTLS=active'; do
  if has_code "$OPENSIPS_CFG" "$forced"; then
    fail "$OPENSIPS_CFG asks rtpengine for $forced: the edge relays plain RTP and must not force SRTP or DTLS"
  fi
done
ok "OpenSIPS admits by the allow-list, includes the defs file and forces no SRTP"

# 4. The dispatcher holds exactly one destination: the active Asterisk's
#    moving address, over TCP.
expected=$(sed -n 's/^# edge-check: active-asterisk //p' "$DEFS_CFG" | head -n 1 | tr -d '\r')
if [ -z "$expected" ]; then
  fail "$DEFS_CFG has no 'edge-check: active-asterisk' line; render it from opensips-edge.defs.cfg.tmpl"
fi
report=$(awk -v expected="$expected" "$AWK_IP"'
  { sub(/\r$/, "") }
  NR == 1 {
    if ($0 !~ /^id\(int,auto\) setid\(int\) destination\(string\) /) { msg = "the first line is not the dispatcher table header"; bad = 1; exit }
    next
  }
  /^[[:space:]]*$/ { next }
  {
    rows++
    line = $0
    gsub(/\\:/, "\001", line)
    split(line, f, ":")
    setid = f[2]
    dest = f[3]
    gsub(/\001/, ":", dest)
  }
  END {
    if (bad) { print msg; exit 1 }
    if (rows != 1) { print "the dispatcher must hold exactly one destination; it holds " rows + 0; exit 1 }
    host = dest
    sub(/^sips?:/, "", host)
    sub(/^[^@]*@/, "", host)
    if (host ~ /^\[/) { sub(/\].*$/, "]", host) } else { sub(/[:;].*$/, "", host) }
    if (loopback(host)) { print "the destination " dest " is loopback (the canary'"'"'s Asterisk on this box), not the active Asterisk"; exit 1 }
    if (tolower(dest) !~ /;transport=tcp(;|$)/) { print "the destination " dest " is not over TCP (the private network'"'"'s MTU is 1400)"; exit 1 }
    if (setid != "1") { print "the destination is in set " setid ", but the edge selects set 1"; exit 1 }
    if (dest != expected) { print "the destination " dest " is not the active-Asterisk address the defs file names (" expected ")"; exit 1 }
  }
' "$DISPATCHER_TABLE") || fail "$DISPATCHER_TABLE: $report"
ok "the dispatcher has one destination: $expected"

# 5. The allow-list names the SIP servers one by one, over TCP, and has no
#    loopback and no whole private network (the canary's catch-all list).
counts=$(awk "$AWK_IP"'
  { sub(/\r$/, "") }
  NR == 1 {
    if ($0 !~ /^id\(int,auto\) grp\(int\) ip\(string\) mask\(int\) port\(int\) proto\(string\) /) { msg = "the first line is not the address table header"; bad = 1; exit }
    next
  }
  /^[[:space:]]*$/ { next }
  {
    line = $0
    gsub(/\\:/, "\001", line)
    n = split(line, f, ":")
    if (n != 8) { msg = "line " NR ": expected 8 fields, found " n; bad = 1; exit }
    grp = f[2]; ip = f[3]; mask = f[4]; proto = tolower(f[6]); info = f[8]
    if (loopback(ip)) { msg = "line " NR ": loopback is on the allow-list (the canary'"'"'s admission); remove it"; bad = 1; exit }
    if (!ipv4(ip)) { msg = "line " NR ": " ip " is not an IPv4 address"; bad = 1; exit }
    if (mask !~ /^[0-9]+$/ || mask + 0 > 32) { msg = "line " NR ": mask " mask " is not 0-32"; bad = 1; exit }
    if (mask + 0 == 0) { msg = "line " NR ": mask 0 admits every address"; bad = 1; exit }
    if (private_net(ip) && mask + 0 < 32) { msg = "line " NR ": " ip "/" mask " admits a whole private network (the canary'"'"'s catch-all list); list each server as /32"; bad = 1; exit }
    if (grp == "1") {
      sip++
      if (mask + 0 != 32 || proto != "tcp") { msg = "line " NR ": a SIP server must be one address (/32) over tcp"; bad = 1; exit }
      if (info !~ /^sip-server/) { msg = "line " NR ": a group 1 row must be a sip-server row"; bad = 1; exit }
    } else if (grp == "2") {
      carriers++
      if (info !~ /^carrier/) { msg = "line " NR ": a group 2 row must be a carrier row"; bad = 1; exit }
    } else {
      msg = "line " NR ": group " grp " is neither 1 (SIP servers) nor 2 (carriers)"; bad = 1; exit
    }
  }
  END {
    if (bad) { print msg; exit 1 }
    if (sip + 0 == 0) { print "no SIP server (group 1) is on the allow-list"; exit 1 }
    print sip + 0, carriers + 0
  }
' "$ADDRESS_TABLE") || fail "$ADDRESS_TABLE: $counts"
sip_rows=${counts% *}
carrier_rows=${counts#* }
ok "the allow-list has $sip_rows SIP server rows and no loopback or catch-all row"
if [ "$carrier_rows" = "0" ]; then
  echo "[WARN] no carrier (group 2) is on the allow-list yet: every call from outside is refused until the carrier rows are added"
fi

# 6. rtpengine has a public and a private interface and forces no SRTP.
report=$(awk "$AWK_IP"'
  { sub(/\r$/, "") }
  /^[[:space:]]*#/ || /^[[:space:]]*$/ { next }
  /^[[:space:]]*\[/ { section = $0; gsub(/[[:space:]]/, "", section); next }
  section == "[rtpengine]" && /=/ {
    key = $0; sub(/=.*/, "", key); gsub(/[[:space:]]/, "", key)
    val = $0; sub(/^[^=]*=/, "", val); gsub(/^[[:space:]]+|[[:space:]]+$/, "", val)
    seen[key] = val
  }
  END {
    if ("force-srtp" in seen) { print "force-srtp is set (the canary'"'"'s SRTP forcing): the edge relays plain RTP"; exit 1 }
    if (!("interface" in seen)) { print "no interface line in [rtpengine]"; exit 1 }
    n = split(seen["interface"], parts, ";")
    for (i = 1; i <= n; i++) {
      if (split(parts[i], pair, "/") != 2) { print "interface entry " parts[i] " is not name/address"; exit 1 }
      if (pair[1] in iface) { print "interface " pair[1] " is named twice"; exit 1 }
      iface[pair[1]] = pair[2]
    }
    if (n != 2 || !("pub" in iface) || !("priv" in iface)) { print "interface must name exactly pub and priv, found: " seen["interface"]; exit 1 }
    if (!ipv4(iface["pub"]) || loopback(iface["pub"]) || private_net(iface["pub"])) { print "the pub interface " iface["pub"] " is not a public address"; exit 1 }
    if (!ipv4(iface["priv"]) || !private_net(iface["priv"])) { print "the priv interface " iface["priv"] " is not a private address"; exit 1 }
    if ("strict-source" in seen) { print "strict-source belongs on media commands"; exit 1 }
    if (seen["endpoint-learning"] != "heuristic") { print "endpoint-learning must be heuristic"; exit 1 }
    if (seen["listen-ng"] !~ /^127\.0\.0\.1:[0-9]+$/) { print "listen-ng must be on 127.0.0.1 (only the local OpenSIPS controls rtpengine)"; exit 1 }
    if (seen["port-min"] !~ /^[0-9]+$/ || seen["port-max"] !~ /^[0-9]+$/ || seen["port-min"] + 0 >= seen["port-max"] + 0) { print "port-min and port-max must be a range"; exit 1 }
  }
' "$RTPENGINE_CONF") || fail "$RTPENGINE_CONF: $report"
ok "rtpengine bridges pub and priv, with strict source, and forces no SRTP"

# 7. When the installed OpenSIPS ships its own db_text table headers, ours
#    must be the same.
for table in dispatcher address; do
  if [ -f "$SCHEMA_DIR/$table" ]; then
    want=$(head -n 1 "$SCHEMA_DIR/$table" | tr -d '\r' | sed 's/[[:space:]]*$//')
    have=$(head -n 1 "$DBTEXT_DIR/$table" | tr -d '\r' | sed 's/[[:space:]]*$//')
    if [ "$want" != "$have" ]; then
      fail "$DBTEXT_DIR/$table: the header differs from the installed OpenSIPS's $SCHEMA_DIR/$table"
    fi
    ok "the $table table header matches the installed OpenSIPS"
  else
    echo "[INFO] $SCHEMA_DIR/$table not found: the $table header was not compared with the installed OpenSIPS"
  fi
done

echo "Edge configuration assertions PASSED."
