# Firewall per role

`firewall-role.sh` sets the firewall (ufw, the tool today's server already
uses) of ONE new server of the HA layout, by its role: `edge`, `sip`, `app` or
`db`. Incoming traffic the role's table does not list is dropped; outgoing
traffic stays allowed, as on today's server. **It never runs on today's single
server**: it refuses when `/etc/talky/role.env` is absent or names the role
`all`. That server keeps `scripts/firewall-setup.sh`.

## The rules, per role

Every role: SSH (TCP 22) from `ADMIN_SOURCE_CIDR` only; default deny incoming,
allow outgoing. "Private" means on the private interface, from the exact
addresses named (never the whole private range). Nothing from the internet
reaches a SIP, application or database server.

| Role | Allowed in |
|---|---|
| edge | Public signalling on UDP and TCP 5060 from listed carriers. Public audio on UDP 30000-34999 from their listed audio networks. Private TCP 5060 and UDP 30000-34999 from both SIP nodes and the active address. Private TCP 8888 from the two SIP nodes for restricted SSH commands. VRRP and TCP 5566 only from the other edge. UDP 5060 keeps the per-source cap of 100 packets/s with burst 200. |
| sip | Private, from edge-1, edge-2 and the edge's private moving address: TCP 5060 and UDP 10000-20000. Private, from APP-1 and APP-2 only: TCP 8088 (ARI) and UDP 10000-20000 (gateway audio to Asterisk). VRRP from the other SIP server only. |
| app | Private: TCP 443 and the load balancer health port from `LB_SOURCE_CIDR` only; the private call port from the other APP only; UDP 32000-32999 (Asterisk audio to the gateway) from SIP-1, SIP-2 and the active-Asterisk address. On app1 only (the third etcd and Sentinel vote): TCP 2379, 2380 and 26379 from DB-1 and DB-2. |
| db | Private: PostgreSQL 5432 and Patroni 8008 from APP-1, APP-2, SIP-1, SIP-2 and the other DB; Redis 6379 from APP-1, APP-2, SIP-1, SIP-2 and the other DB; Sentinel 26379 and etcd 2380 from the other DB and app1; etcd 2379 from the other DB. |

At the edge the carrier and cap lines also go into ufw's `before.rules`, ahead
of ufw's accept for open connections, so a carrier removed from the list loses
a connection that was already open (the pattern of today's script).

## Render the values and run a dry run (any machine, no root)

```sh
python infra/ha/render.py --inventory infra/ha/inventory.example --node edge1 \
    --template infra/ha/phone/firewall/firewall-values.env.tmpl --out /tmp/fw-edge1.env
printf 'TALKY_SERVER_ROLES=edge\n' > /tmp/role-edge.env
TALKY_ROLE_FILE=/tmp/role-edge.env bash infra/ha/phone/firewall/firewall-role.sh \
    --role edge --values /tmp/fw-edge1.env --dry-run
```

The dry run prints every rule, one per line, in the order a real run applies
them, and changes nothing (no root, no firewall tool). `ufw ...` lines are ufw
commands; `before.rules ...` lines go into ufw's `before.rules` between
`# BEGIN TALKY ROLE FIREWALL` and `# END TALKY ROLE FIREWALL`. A dry run may
name a role other than the role file's; a real run may not.

Carrier lists, the SIP cap, the edge management port and the audio ranges are
in `inventory.example/23-firewall.env`. Carrier entries must be internet
addresses no wider than /16; the values file is refused otherwise, and so is a
public address where a private one belongs.

## A real run, and the roll-back

On the server, as root, with the rendered values file owned by root and not
writable by others: `firewall-role.sh --role <role> --values <file>`. It
refuses unless the role file names exactly that role, the server holds the
node's private address, and (when visible) the SSH session comes from the
admin range. It then saves the current rules under `/root`, arms
`talky-firewall-rollback.timer` (ufw is **disabled** after three minutes),
resets ufw, writes the rules and enables ufw. From a NEW SSH session, check
SSH and the role's traffic, then run `firewall-role.sh --confirm`. Without the
confirmation the server is left with no firewall, which is the safe side for a
lock-out but must be fixed by running again.

## What only real servers prove

The tests (`python -I backend/tests/unit/test_infra_ha_firewall.py`) check the
printed rules against the tables. Not proven here: that ufw accepts every line
(interface names with a dot, `proto 112` in `before.rules`); that the roll-back
timer fires and `--confirm` cancels it; that carriers' SIP and audio pass and
scanners are dropped; that VRRP between each pair passes. ufw does not filter
ports that Docker publishes, so the role servers must run their services
outside Docker. IPv6 gets no allow rule at all.
