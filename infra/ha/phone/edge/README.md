# SIP edge pair: OpenSIPS and rtpengine

The proxy configuration of the two edge servers (LB-SIP-1 and LB-SIP-2) that
stand between the carriers and the SIP servers, behind one moving public SIP
address. **Nothing installs these files, and today's single server does not
change**: it keeps taking and placing calls exactly as before.

## Call paths

- **In.** A carrier sends to the public SIP address (UDP or TCP 5060). OpenSIPS
  admits it only if its address is a carrier row of the allow-list, removes any
  `X-Talky-*` header it brought, and relays the INVITE over TCP, from the moving
  private address, to the one destination of dispatcher set 1: the active
  Asterisk's moving address. No Asterisk answering: 503.
- **Out.** A SIP server sends through the moving private address (TCP 5060, its
  outbound proxy). OpenSIPS admits it only as a SIP-server row (TCP only) and
  relays calls and qualify OPTIONS to the carrier from the public SIP address,
  over the carrier's transport (TCP if the URI asks for it, else UDP).
- **Inside a call.** Topology hiding keeps the edge in the path of every call:
  each side sees the edge's own address in Via, Record-Route and Contact, never
  a private one. ACK, BYE, PRACK, UPDATE, INFO and re-INVITE follow in both
  directions.
- **Audio.** rtpengine bridges `pub` (this edge's own public address) and `priv`
  (its own private address), plain RTP on both sides; nothing forces SRTP or
  DTLS. Strict source and heuristic learning are on.
- **Refused.** Any address that is neither a carrier nor a SIP server gets 403,
  or no reply once pike sees it flood. REGISTER is refused from carriers and,
  for now, from the SIP servers. Carriers' new requests other than INVITE and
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
both servers. Needed: OpenSIPS 3.4 with the db_text, permissions, dispatcher,
dialog, topology_hiding and rtpengine modules; rtpengine mr13.4.1.1 or later.
MI for health checks: `opensips-cli -o fifo_file=/run/opensips/opensips_fifo -x mi uptime`.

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

## Added later (marked `EDGE-HOOK` in `opensips-edge.cfg`)

- `line-registration`: each line registered once, by the edge that holds the
  public address: `uac_registrant`, `uac_auth` and `clusterer`, a registrant
  table in the same db_text folder, a sharing tag that the keepalived notify
  script makes active on the master only, the trunk passwords on the edge
  servers (an owner decision), and the carriers' registrar addresses on the
  allow-list.
- `registration-through-the-edge`: where Asterisk registers the lines itself,
  relay its REGISTER with the Contact rewritten to the public SIP address.
- `trunk-identification`: the header that tells Asterisk which trunk a call
  came in on.
- TLS on 5061, only if a live trunk uses it.

## Only provable with real servers and a spare line

- `opensips -C -f /etc/opensips/opensips.cfg` and
  `rtpengine --config-file=/etc/rtpengine/rtpengine.conf --foreground --log-stderr`
  on the installed files: nothing here has been run by OpenSIPS or rtpengine.
- One real call in and one out; audio both ways with strict source; a capture on
  both interfaces showing no private address towards the carrier (the From host
  depends on the Asterisk endpoint's `from_domain`).
- The carriers accepting audio from both edges' own public addresses.
- A failover: calls in progress lose signalling and audio (dialog and rtpengine
  state live on one edge); new calls work once the addresses have moved.
