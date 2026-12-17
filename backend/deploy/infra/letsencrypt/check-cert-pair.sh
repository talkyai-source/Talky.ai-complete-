#!/bin/sh
set -eu
export LC_ALL=C
fail() { echo "certificate check: $1" >&2; exit 1; }
usage() { fail 'usage: check-cert-pair.sh [--min-days N] fullchain.pem'; }
days=
file=
while [ "$#" -gt 0 ]; do
    case "$1" in
        --min-days)
            [ "$#" -ge 2 ] && [ -z "$days" ] || usage
            shift
            case "$1" in ''|*[!0-9]*|0?*|??????*) usage ;; esac
            [ "$1" -le 24855 ] || usage
            days=$1 ;;
        -*) usage ;;
        *) [ -z "$file" ] || usage
           file=$1 ;;
    esac
    shift
done
[ -n "$file" ] || usage
case "${file##*/}" in
    fullchain.pem|cert.pem) ;;
    *) fail 'expected a public fullchain.pem or cert.pem' ;;
esac
[ -f "$file" ] && [ -r "$file" ] || fail 'public certificate unavailable'
# Use one snapshot even when renewal replaces the link between checks.
leaf=$(awk '
    { sub(/\r$/, "") }
    NR == 1 && $0 != "-----BEGIN CERTIFICATE-----" { exit 1 }
    { print }
    $0 == "-----END CERTIFICATE-----" { complete = 1; exit }
    END { if (!complete) exit 1 }
' < "$file") || fail 'expected a PEM certificate'
inspect() {
    report=$(printf '%s\n' "$leaf" | "${OPENSSL_BIN:-openssl}" x509 -noout "$@" 2>/dev/null) || return 1
    printf '%s\n' "$report" | tr -d '\r'
}
names=$(inspect -ext subjectAltName) || fail 'cannot read subject names'
names=$(printf '%s\n' "$names" | sed '1d;s/^[[:space:]]*//' | tr '\n' ' ' | sed 's/ *$//')
[ -n "$names" ] || fail 'no subject alternative names'
expiry=$(inspect -enddate) || fail 'cannot read expiry'
digest=$(inspect -fingerprint -sha256) || fail 'cannot read fingerprint'
printf 'names=%s | expires=%s | sha256=%s\n' "$names" "${expiry#*=}" "${digest#*=}"
if [ -n "$days" ]; then
    inspect -checkend "$((days * 86400))" >/dev/null || fail 'minimum remaining lifetime not met'
fi
