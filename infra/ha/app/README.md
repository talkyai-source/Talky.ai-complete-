# infra/ha/app: the front of an application server

nginx, a local HAProxy and one dialer drop-in for the two application servers
(APP-1, APP-2) behind the app load balancer. **Nothing here is installed on
today's single server**; it keeps its own nginx site in
`backend/deploy/infra/nginx/`.

## Request paths

Use **HAProxy 3.2 LTS or later** on both application servers. After a
start or reload the [initial state](https://docs.haproxy.org/3.2/configuration.html#5.2-init-state)
is fully down. Each target must pass two fresh owner checks before it
can receive requests. Expect 503 responses during that interval. A
healthy proxy process alone does not establish call ownership.

1. A client reaches the load balancer, which passes the TCP connection with a
   PROXY protocol header to nginx on port 443 of either server. TLS ends at
   nginx. The client's address comes from the PROXY header, and nginx trusts it
   only from `LB_SOURCE_CIDR`.
2. **Dashboard routes** (everything not in the route map) go to the local
   dashboard process `127.0.0.1:8001`, falling back to the local call process
   `127.0.0.1:8000`, as today.
3. **Call routes** (the route map: today's entries, unchanged) go to the local
   HAProxy call listener `127.0.0.1:${APP_CALL_OWNER_PORT}`. Every 2 s it checks
   `GET /api/v1/healthz/owner` on this server's call process and on the other
   server's private call listener. It sends each request to the one that
   answers 200 (this server first while both do) and answers 503 at once when
   neither does. A sent request is never retried or redispatched: an originate
   or a hang-up must not run twice, and the owner's own 503 answers must reach
   the dialer.
4. The **private call listener** (`${NODE_PRIVATE_IP}:${APP_CALL_PRIVATE_PORT}`)
   requires mutual TLS and the other server's address, passes only call routes and the
   owner probe, and only to `127.0.0.1:8000`. It never forwards again, so
   nothing loops, and the call process and voice gateway stay on loopback.
5. The **dialer worker** originates through `127.0.0.1:${APP_CALL_OWNER_PORT}`,
   so it reaches the phone owner over the private network.
6. The **health listener** (`${NODE_PRIVATE_IP}:${APP_LB_HEALTH_PORT}`, no PROXY
   protocol) answers the load balancer's `GET /health` from `127.0.0.1:8001`,
   after checking HAProxy on loopback. It returns 503 when either local part
   is unavailable or `${APP_LB_DRAIN_FILE}` exists. Create the file to take
   the server out of rotation and remove it to bring it back. No reload is
   needed.

## Files and where they go

| Repository file | Kind | On each application server |
|---|---|---|
| `nginx/api.app-role.conf` | static | `/etc/nginx/sites-available/talky-app-role`, linked in `sites-enabled` |
| `nginx/talky-call-private.conf` | static | `/etc/nginx/sites-available/talky-call-private`, linked in `sites-enabled` |
| `nginx/<name>.conf.tmpl` (5 files) | rendered | `/etc/nginx/talky-app/<name>.conf` |
| `haproxy/talky-call-owner.cfg.tmpl` | rendered | `/etc/haproxy/conf.d/30-talky-call-owner.cfg` |
| `systemd/talky-dialer-worker.ha.conf.tmpl` | rendered | `/etc/systemd/system/talky-dialer-worker.service.d/30-talky-call-owner.conf` |

The static files hold nginx's own `$` variables, so they are used as they are
and include the small rendered files.

The dialer drop-in sets `API_BASE_URL` on the worker's command line
(`/usr/bin/env API_BASE_URL=... <the unit's own command>`). `Environment=`
would not work: the unit reads `.env` with `EnvironmentFile=`, which overrides
it, and `.env` must keep the public URL that the API processes use for callback
addresses.

The inventory names are in `inventory.example/30-app.env`: `APP_CALL_OWNER_PORT`,
`APP_CALL_PRIVATE_PORT`, `APP_LB_HEALTH_PORT` and `APP_LB_DRAIN_FILE`.

## Render and check

```sh
python -I backend/tests/unit/test_infra_ha_app_front.py
for node in app1 app2; do
  mkdir -p "out/$node"
  for t in infra/ha/app/nginx/*.tmpl infra/ha/app/haproxy/*.tmpl infra/ha/app/systemd/*.tmpl; do
    python infra/ha/render.py --inventory infra/ha/inventory.example --node "$node" \
        --template "$t" --out "out/$node/$(basename "$t" .tmpl)"
  done
done
```

On the server, after installing every file: `nginx -t`;
`haproxy -c -f /etc/haproxy/haproxy.cfg -f /etc/haproxy/conf.d`;
`systemctl daemon-reload`, restart `talky-dialer-worker`, then
`tr '\0' '\n' < /proc/$(systemctl show -p MainPID --value talky-dialer-worker)/environ | grep '^API_BASE_URL='`.

## Before installing

- The app must serve `GET /api/v1/healthz/owner`: 200 on the phone owner and
  503 otherwise. Until it does, HAProxy marks both servers down and every call
  route answers 503.
- Remove the distribution's default nginx site, and never enable today's
  single-server site on an application server. nginx applies `proxy_protocol`
  to every site on the same port, and the two sites define the same maps and
  upstreams.
- HAProxy must load `/etc/haproxy/conf.d` after its main file. On
  Debian/Ubuntu, add `-f /etc/haproxy/conf.d` to `EXTRAOPTS` in
  `/etc/default/haproxy`, keeping `-S /run/haproxy-master.sock`.
- nginx binds the private address. Enable the system's network wait service
  for that interface. The role installer orders nginx after network readiness
  and HAProxy and retries on startup failure. Check that nginx includes the
  [auth request module](https://nginx.org/en/docs/http/ngx_http_auth_request_module.html).
- The certificate must be in `/etc/letsencrypt/live/${API_DOMAIN}/`, and
  `options-ssl-nginx.conf` and `ssl-dhparams.pem` (from the certbot nginx
  package) must be in `/etc/letsencrypt/`.
- Permit `APP_CALL_PRIVATE_PORT` between the application servers only.
  Restrict `APP_LB_HEALTH_PORT` and port 443 to `LB_SOURCE_CIDR`. Keep
  port 80 closed. Use HTTPS links and handle redirects at the public entry
  point if needed. The optional nginx redirect has no inbound firewall rule.

## Private call certificates

Issue a distinct certificate for each APP from a CA dedicated to this pair.
Use the node's DNS name (`app1.internal` or `app2.internal`) as its SAN
and include both server and client authentication usages. Provision the CA
certificate as `/etc/talky/peer-tls/ca.crt` on both hosts, and the local
chain and private material as `node.crt`, `node.key` and a combined
`node.pem` for HAProxy in that directory. Restrict private files to the
service startup account with mode 0600. Never put CA signing material on
either APP. These files are independent of public API certificate renewal.

HAProxy checks the peer name and certificate on requests and health
checks. nginx requires a verified client and enforces the peer IP rule.
See [HAProxy server verification](https://docs.haproxy.org/3.2/configuration.html#5.2-verifyhost)
and [nginx client verification](https://nginx.org/en/docs/http/ngx_http_ssl_module.html#ssl_verify_client).
In the lab, verify that an unrelated certificate and plaintext HTTP fail,
and that the authorized peer receives the correct owner status. Stop the
local call proxy in isolation and confirm the health listener fails while
the dashboard stays up. A reachable proxy without a current phone owner
still permits dashboard traffic. Track the owner probe separately.

## One process controls the phones

With `TALKY_MULTI_SERVER=true` both call processes must use the same
writable PostgreSQL database through the primary listener. The phone
owner reserves one session in its existing primary pool and holds an
advisory lock on it. Set `PG_POOL_MAX_SIZE` to at least two and leave
enough capacity for normal work. Use session-preserving connections.
Transaction pooling cannot preserve this lock. Allow the role to set
its own idle session timeout to 30 seconds. Verify that the connection
is released when the process stops or its proof expires.

The session is an additional check on the Redis lease. A new process
waits 16 seconds after winning both, then proves both again before
admitting traffic. The owner checks every four seconds. A closed session
or an expired 12-second local proof stops admission even before a delayed
heartbeat runs. The Redis lease lasts 60 seconds and the standby retries
every 10–12 seconds. Allow for this interval, the handoff, ARI startup
and health-check convergence during a switch.

The design depends on a single writable PostgreSQL primary. Keep both
applications on the same database and isolate any former writer before
admitting traffic. An extended database outage can interrupt phone
control even when Redis is available. A lost lease can also interrupt
existing calls. Measure this with a spare line during the
[Redis drill](../../../docs/ha/drill-redis-failover.md). On the original
single-server configuration no session is reserved for call ownership.

## What only real servers and the real load balancer prove

- On each server, run `haproxy -c` with every configured fragment and
  the deployed certificate bundle. Restart with no eligible owner and
  confirm that no call reaches either handler before the first two
  positive checks.
- PROXY protocol from the real load balancer, and that the real client address
  reaches the app.
- Whether the load balancer's health check sends a PROXY header. If it does,
  the health listener needs `proxy_protocol` on its `listen` line.
- How fast a drain takes effect, and how fast HAProxy follows a takeover (two
  checks 2 s apart, plus the takeover itself).
- WebSocket calls idle for more than 3 minutes through the load balancer, and a
  50 MB upload.
- The firewall and the boot order.
