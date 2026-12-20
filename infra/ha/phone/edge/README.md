# SIP edge pair: OpenSIPS and rtpengine

The proxy configuration of the two edge servers (LB-SIP-1 and LB-SIP-2) that
stand between the carriers and the SIP servers, behind one moving public SIP
address. **Nothing installs these files, and today's single server does not
change**: it keeps taking and placing calls exactly as before.

## Call paths

- **In.** A carrier sends to the public SIP address (UDP or TCP 5060). OpenSIPS
  admits it only if its address is a carrier row of the allow-list, removes any
  routing hints for trunk, policy, original DID and agent, and relays the
  INVITE over TCP, from the moving
  private address, to the one destination of dispatcher set 1: the active
  Asterisk's moving address. No Asterisk answering: 503.
- **Out.** A SIP server sends through the moving private address (TCP 5060, its
  outbound proxy). OpenSIPS admits it only as a SIP-server row (TCP only) and
  relays calls and qualify OPTIONS to the carrier from the public SIP address,
  over the carrier's transport (TCP if the URI asks for it, else UDP).
- **Inside a call.** Topology hiding removes the original Via and Record-Route
  and rewrites Contact. The edge checks the signalling IP, side and From tag
  before routing ACK, BYE, PRACK, UPDATE, INFO or re-INVITE. CANCEL also needs
  a matching transaction. Each call assumes a single answering leg and stable
  signalling addresses. Check early and confirmed dialogs on a spare line.
  A provider that switches source during a call needs separate qualification.
- **Outside calls.** Forwarded REGISTER and qualify OPTIONS use
  [transaction-level topology hiding](https://docs.opensips.org/manual/3-6/modules/topology_hiding/).
  The edge supplies the public registration Contact and removes the private
  Contact on OPTIONS. Asterisk can add the same proxy Route twice when the
  endpoint and AOR both specify it. New qualify requests discard those routes
  and use the carrier in the Request-URI. Keep the edge as the only outbound
  proxy for qualification.
- **Audio.** rtpengine bridges `pub` (this edge's own public address) and `priv`
  (its own private address), plain RTP on both sides; nothing forces SRTP or
  DTLS. Strict source and heuristic learning are on.
- **Refused.** Any address that is neither a carrier nor a SIP server gets 403,
  or no reply once pike sees it flood. REGISTER is refused from carriers and,
  unless registering through the edge, from SIP servers. New requests other than INVITE and
  OPTIONS get 405. Carrier traffic goes through the single-number canary's rate
  limits; the SIP servers are not rate-limited.

## Files

| File | Kind | Goes to (on each edge server) |
|---|---|---|
| `opensips-edge.cfg` | static, used as it is | `/etc/opensips/opensips.cfg` |
| `opensips-edge.defs.cfg.tmpl` | rendered per server | `/etc/opensips/opensips-edge.defs.cfg` |
| `dispatcher.list.tmpl` | rendered, same on both | `/etc/opensips/dbtext/dispatcher` |
| `address.list.tmpl` | rendered, same on both | `/etc/opensips/dbtext/address` |
| `rtpengine-edge.conf.tmpl` | rendered per server | `/etc/rtpengine/rtpengine.conf` |
| `assert_edge_config.sh` | static | runs before OpenSIPS and rtpengine start (`ExecStartPre=`) |

The install step also copies `version` from the installed OpenSIPS
(`/usr/share/opensips/dbtext/opensips/version`) into `/etc/opensips/dbtext/`,
and sets `net.ipv4.ip_nonlocal_bind=1`: OpenSIPS binds both moving addresses on
both servers. Use [OpenSIPS 3.6 LTS](https://opensips.org/About/AvailableVersions)
with the db_text, permissions, dispatcher, dialog, topology_hiding and
rtpengine modules. Use rtpengine mr13.4.1.1 or later.
Configure the management client to use `/run/opensips/opensips_fifo`.
Run `opensips-cli -x mi uptime` and `opensips-cli -x mi rtpengine_show`
under the keepalived script account before enabling failover.
The first invocation can spend over a second loading the Python modules.
Repeat both commands under load. Each must finish within one second and
the complete `check_edge.sh` must fit its two-second polling interval.

If OpenSIPS starts first, it can temporarily disable the relay. A direct
ping can then succeed while SIP offers still fail. OpenSIPS waits two
seconds before retrying the local relay and scans once a second for
[disabled nodes](https://docs.opensips.org/manual/3-6/modules/rtpengine/).
Test both startup orders. While the relay is disabled, the edge must fail
its health check. After recovery verify an inbound and an outbound test
call with audio in both directions before admitting carrier traffic.

## Render and check

```sh
python infra/ha/render.py --inventory infra/ha/inventory.example --node edge1 \
    --template infra/ha/phone/edge/rtpengine-edge.conf.tmpl --out /tmp/edge1/rtpengine.conf
```

Do the same for the other three templates (edge2 likewise), then run
`assert_edge_config.sh` on the server, or on copies by pointing the `EDGE_*`
settings named at its top at them. It fails on: more or fewer than one
dispatcher destination, a loopback or non-TCP destination, `force-srtp`, an
rtpengine without both `pub` and `priv`, loopback or a whole private network on
the allow-list, a source-regex (canary) admission, SRTP or DTLS asked of
rtpengine, a placeholder left. Tests (standard library only):
`python -I backend/tests/unit/test_infra_ha_edge.py`.

## The allow-list's two parts

A db_text table holds no comments, so its parts are marked by group. **Group 1**
(`sip-server-*`, one address, TCP) comes from `address.list.tmpl`: SIP-1, SIP-2
and the active Asterisk's moving address, which Asterisk sends from. **Group 2**
(`carrier-*`) belongs to the carrier-list generator: it keeps group 1 as
rendered, rewrites group 2 from the database, then runs
`opensips-cli -x mi address_reload`. Until carrier rows exist, every call from
outside is refused (the start-up check warns).

## Line inventory and registration

Use the OpenSIPS 3.6 db_text schema (address 5, dispatcher 9, registrant 3).
Install proto_bin, clusterer, uac_auth and uac_registrant. On Ubuntu the
project's `opensips-auth-modules` package supplies uac_auth. Keep its
version identical to the core package. The [binary interface](https://docs.opensips.org/manual/3-6/modules/proto_bin/)
uses TCP. Restrict port 5566 to the other peer on the private interface.
Check `ss -lnt 'sport = :5566'` and confirm both peers report a live
cluster link. Both nodes start with the lines/1 tag
in backup. The keepalived MASTER notification activates it. Confirm tag
agreement after every restart and before admitting traffic. A partition
or a restart without a keepalived transition needs operator verification.
Do not assume VRRP alone fences an isolated master.

The edge [registration timer](https://docs.opensips.org/manual/3-6/modules/uac_registrant/)
must be shorter than the minimum 60-second registration lifetime.
OpenSIPS can omit a short-lived row with its default 100-second timer.
The 3.6 module uses integer seconds. A 15-second renewal lead and eight
buckets give a one-second tick and an eight-second sweep. This leaves
time for the exchange even if a reply arrives just after a check.
The carrier's granted expiry controls renewal. A timer check does not
send a fresh REGISTER for every line. Measure the margin on the installed
version and under load. Before admitting traffic, match the expected line count
to `reg_list`, verify each active line reaches `REGISTERED_STATE` and
observe the next renewal at the provider.

In edge mode the private registrant table contains authentication material.
Do not enable this mode on live hosts without approval. In asterisk mode
the table contains only its schema. Render both the SIP and edge files
with the same TELEPHONY_SIP_EDGE_REGISTRATION. Validate registration and
deregistration on a spare line before use. The carrier source and exact
assigned number select the trunk. Unknown or conflicting routes fail closed.

See [transaction AVPs](https://docs.opensips.org/manual/3-6/modules/tm/),
[media directions](https://docs.opensips.org/manual/3-6/modules/rtpengine/),
[registration](https://docs.opensips.org/manual/3-6/modules/uac_registrant/)
and [sharing tags](https://docs.opensips.org/manual/3-6/modules/clusterer/).
Set the media source check on every offer and answer.

## Provision the restricted inventory channel

1. On both edges, seed `/etc/opensips/dbtext/` with the installed `version`
   file, the rendered `dispatcher` and `address` files, and only the header
   from the installed `registrant` table. Verify the 3.6 schema files are
   available under `/usr/share/opensips/dbtext/opensips`. Give a dedicated
   `talky-sync` account write access to the two replaceable tables and the
   receipt. Use a root-owned, sticky, setgid directory with a private group
   (mode 3770), tables owned by `talky-sync` with mode 0640, and root-owned
   static files. Only OpenSIPS and the restricted writer need group access.
   Do not let the writer modify the configuration, schema, or receiver.
2. Install `receive_inventory.py` root-owned on each edge. Bind a dedicated SSH
   listener to the private addresses on TCP 8888, including the moving address.
   Permit only the two SIP nodes with pinned identities, disable interactive
   login and forwarding, and force `/usr/bin/python3 -I /opt/talky-infra/bin/receive_inventory.py`
   for this account. Restrict its management access to the local FIFO. The
   accepted commands are `install-inventory`, `registration-state` and
   `health-state`. Never expose the management API on the network.
3. On each SIP node, create `/etc/talky/edge-sync.conf` for the `talky`
   account. Pin both fixed addresses and both verified host identities for
   the moving address on port 8888. Use a dedicated identity, batch mode,
   `IdentitiesOnly yes` and a read-only `UserKnownHostsFile`. Test both
   fixed addresses and the moving address. Never accept a new host silently.
4. Install the SIP node's rendered `/etc/talky/sip.env` and a root-only
   `/etc/talky/edge-inventory.env` for systemd. Supply `ENVIRONMENT=production`,
   `DATABASE_URL` and the same connector encryption settings as the reconciler.
   The reviewed `/etc/talky/carrier-sources.json` maps a lower-case SIP domain
   to an array of signalling IPs, for example `{"sip.example.com":["192.0.2.55"]}`.
   Keep that list consistent with the firewall. Audio networks are separate.
5. On the active SIP node, first compare the reconciler's assignments to
   the carrier list. Use `scripts/render_edge_inventory.py --output DIRECTORY
   --carriers /etc/talky/carrier-sources.json` from the backend with its
   Python environment and the two settings files loaded. The directory must
   be private, mode 0700. Add `--check` to compare an existing copy. Never
   print tables. The two source tables are confidential even during a dry run.
6. Start the `talky-edge-inventory.timer` only after approving registration
   policy. The active SIP node publishes to both peers. No receipt is valid
   until both reloads on that host succeed. A failed reload restores the
   previous files and attempts both reloads again. On failure, inspect both
   hosts, withhold traffic, repair and repeat until both receipts agree.
   Recheck the sharing tag and the reduced registration state on the master.

The permissions table maps a source IP and an exact carrier account or
verified DID to a trunk and the dialplan account. Internal extensions use
their account digits. The edge discards an outside trunk header and derives
both fields from that mapping. See the [permissions pattern rules](https://docs.opensips.org/manual/3-6/modules/permissions/)
and [string transformations](https://docs.opensips.org/manual/3-6/script-tran/).

## Only provable with real servers and a spare line

- On each host run `assert_edge_config.sh` with the vendor schema available
  and `opensips -C -f /etc/opensips/opensips.cfg`. Confirm the management
  FIFO is reachable and a private TCP OPTIONS request receives 200.
  In an isolated lab start a single media daemon with
  `rtpengine --config-file=/etc/rtpengine/rtpengine.conf --foreground --log-stderr`
  and check the local control socket before admitting calls.
- One real call in and one out; audio both ways with strict source; a capture on
  both interfaces showing no private address towards the carrier (the From host
  depends on the Asterisk endpoint's `from_domain`).
- The carriers accepting audio from both edges' own public addresses.
- Verify that a qualify request arrives at the intended provider, with a
  single public Via and no private Route or Contact. A local error reply can
  still make a contact appear available. In forwarded registration mode
  verify the public Contact remains stable through a challenge, renewal and
  withdrawal with zero expiry. Check the reply reaches the originating PBX.
- A failover: calls in progress lose signalling and audio (dialog and rtpengine
  state live on one edge); new calls work once the addresses have moved.
