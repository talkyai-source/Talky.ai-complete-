# Phone failover with keepalived

Nothing here is installed on today's single server. These files serve the two
phone pairs of the HA layout.

## Which address moves when

| Pair | Moves | When |
|---|---|---|
| Edge (LB-SIP-1/2) | `PUBLIC_SIP_IP` on `PUBLIC_INTERFACE` **and** `EDGE_PRIVATE_VIP` on `PRIVATE_INTERFACE`, together: two VRRP instances in one `vrrp_sync_group` | `check_edge.sh` fails twice in a row, the private or public interface goes down, or keepalived stops on the holder |
| SIP (Asterisk 1/2) | `ACTIVE_ASTERISK_IP` on `PRIVATE_INTERFACE` | `check_asterisk.sh health` fails twice in a row, the private interface goes down, or keepalived stops on the holder |

- Every instance starts as `BACKUP` with `nopreempt`. A server that comes back
  never takes an address back in the middle of calls: the address stays where
  it is until its holder fails.
- Both servers of a pair have the same base priority (`KEEPALIVED_PRIORITY`).
  The priority only decides an election in which both servers stand at once
  (cold start, or the end of a private-network split); VRRP gives a tie to the
  higher private address. To prefer one server, render its file with
  `--set KEEPALIVED_PRIORITY=110`.
- All VRRP adverts travel unicast on the private network between the two
  fixed private addresses. The public address is placed on the public
  interface with `dev`; that interface is tracked, so a dead public link moves
  the pair too.
- **No VRRP password.** A VRRP `PASS` value travels in clear text in every
  advert, and VRRPv3 has no authentication at all. Rendered files hold no
  shared value. Instead: unicast peers only, `check_unicast_src` (adverts from
  any other source are dropped), and a firewall that admits VRRP (protocol
  112) from the peer's private address only.

## What each check looks at, and what it deliberately ignores

| Check | Looks at (each under `timeout`) | Ignores, on purpose |
|---|---|---|
| `check_edge.sh` (weight 0, failure causes FAULT) | Private interface up (sysfs `operstate` up or unknown, `carrier` 1). OpenSIPS returns uptime and shows one enabled local relay (1 s per request). That relay answers an ng `ping` on `127.0.0.1:2223` within 1 s. | Both edges share Asterisk and the carrier registrations. Checking either could make both edges give up the addresses together. |
| `check_asterisk.sh health` (weight 0) | `asterisk -rx 'core show uptime'` answers with a system uptime within 2 s; `pjsip show transports` lists `ASTERISK_EDGE_TRANSPORT` as `tcp` | the live-call count, registrations, `ari show apps` (the standby has no application connected) |
| `check_asterisk.sh stamp` (weight -20) | the reconciler stamp `SIP_RECONCILE_STAMP_FILE` is at most 600 s old | Asterisk itself. An old or missing stamp only **lowers** the priority (100 → 80). It never faults, and with `nopreempt` it never moves the address away from its holder |

Exit codes: 0 healthy; edge 1 = management interface, 2 = rtpengine,
3 = interface; Asterisk health 1 = uptime, 2 = transport; stamp 1 = old or
missing; 64 = usage. Each failure prints one line on stderr.

The limits are optional arguments: `--mi-timeout` and `--ng-timeout` on the
edge check, `--timeout` on the Asterisk health check (whole seconds 1-30; 0
would switch `timeout` off and is refused). The templates pass none, so the
limits above apply. Raise one in the template only if the lab shows the real
tool needs it.

## State files for other jobs

`notify_edge.sh` and `notify_sip.sh` run on every transition (MASTER, BACKUP,
FAULT, STOP). They atomically replace `EDGE_KEEPALIVED_STATE_FILE` or
`SIP_KEEPALIVED_STATE_FILE` with `KEEPALIVED_PAIR`, `KEEPALIVED_STATE`,
`KEEPALIVED_STATE_SINCE` (UTC) and `KEEPALIVED_STATE_EPOCH`, log one line
(tag `talky-keepalived`), and always exit 0. The file records the last
transition. A job that must know "do I hold the address now" checks the
address itself (`ip -o addr`).

On MASTER, `notify_edge.sh` asks OpenSIPS to activate the `lines/1` sharing
tag when the registrant table exists. The hook logs any command failure
and still exits successfully, so confirm activation separately. On each
edge, inspect `opensips-cli -x mi clusterer_list_shtags`. Only the holder
of both addresses should report the tag active. In edge registration mode,
verify a single registration and a timely renewal at the carrier. In
Asterisk registration mode the edge table has only its header.

If the addresses and the tag disagree, keep traffic paused. Check the
cluster link and the last notification on both hosts before continuing.
An OpenSIPS restart can leave the tag in backup without another VRRP
transition. Follow the [edge guide](../edge/README.md) and repeat the
[edge drill](../../../../docs/ha/drill-sip-edge.md) after repair.

## Render and install

```sh
python infra/ha/render.py --inventory infra/ha/inventory.example --node edge1 \
    --template infra/ha/phone/keepalived/edge.conf.tmpl --out /tmp/keepalived.conf
python infra/ha/render.py --inventory infra/ha/inventory.example --node sip2 \
    --template infra/ha/phone/keepalived/sip.conf.tmpl --out /tmp/keepalived.conf
```

`edge.conf.tmpl` renders only for `edge1`/`edge2` (it needs `NODE_PUBLIC_IP`),
`sip.conf.tmpl` for `sip1`/`sip2`. On the server, `enable_script_security`
needs root-owned scripts in root-owned folders:

```sh
install -d -o root -g root -m 0755 /etc/keepalived/talky
install -o root -g root -m 0755 check_edge.sh notify_edge.sh /etc/keepalived/talky/       # edge servers
install -o root -g root -m 0755 check_asterisk.sh notify_sip.sh /etc/keepalived/talky/    # SIP servers
install -o root -g root -m 0644 /tmp/keepalived.conf /etc/keepalived/keepalived.conf
```

The scripts are static: per-server values arrive as arguments written by the
rendered configuration. For tests, `KA_ASTERISK`, `KA_OPENSIPS_CLI`,
`KA_PYTHON` (sends the ng ping), `KA_SYSFS_NET` and `KA_LOGGER` replace the
real tools. Tests: `python -I backend/tests/unit/test_infra_ha_keepalived.py`.

## What only real servers can prove

- keepalived accepts the files: `keepalived -t -f /etc/keepalived/keepalived.conf`
  (including `check_unicast_src`, `init_fail`, `notify_stop`, `dev` on a
  virtual address, and `track_interface` inside a sync group member).
- An address moves on the vSwitch and the neighbours follow the gratuitous
  ARP. The public address can move only if the provider routes its subnet to
  the vSwitch; a failover address routed to one server's main address does
  not move by ARP.
- The real tools answer within the configured limits. Test both a cold
  start and repeated probes under load. Check
  that `opensips-cli -x mi uptime` returns an "Up time" field within one
  second, including client startup. Within the same limit, a separate
  `opensips-cli -x mi rtpengine_show` must return set 0 with only
  `udp:127.0.0.1:2223`, a positive weight and `disabled` equal to 0.
  An unavailable or malformed report fails the check even if a direct ping
  would succeed. Verify the complete edge check takes less than two seconds
  on a healthy server. Verify the rtpengine ng ping,
  `asterisk -rx 'core show uptime'` and the expected TCP transport in
  `pjsip show transports`.
- Failover timing (about 4 to 6 s from a failure to the move), and that a
  returning server stays BACKUP while its peer holds the address.
