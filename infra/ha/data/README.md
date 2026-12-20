# infra/ha/data: the database and Redis pair

Templates for PostgreSQL 16 under Patroni, etcd, Redis with Sentinel, the
local HAProxy that every application and SIP server uses to reach them, and an
optional PgBouncer. Nothing here is installed on today's single server.
Values come from `../inventory.example/00-servers.env` (addresses) and
`../inventory.example/10-data.env` (this area).

## Files and the servers that get them

| Template | Rendered for | What it is |
|---|---|---|
| `patroni/patroni.yml.tmpl` | db1, db2 | Patroni: PostgreSQL settings, replication, `pg_hba`, REST API on the private address :8008 |
| `etcd/etcd.conf.yml.tmpl` | db1, db2, app1 | etcd member (three votes) holding Patroni's leader lock |
| `haproxy/haproxy-data.cfg.tmpl` | app1, app2, sip1, sip2 | Two listeners: 127.0.0.1:5432 to the PostgreSQL primary (Patroni `GET /primary` on :8008), 127.0.0.1:6379 to the Redis master (role check). Loaded beside the distribution's `haproxy.cfg` as an extra `-f` file |
| `redis/redis.conf.tmpl` | db1, db2 | Redis bound to the private address and loopback, AOF, `noeviction`, `notify-keyspace-events Ex` |
| `redis/sentinel.conf.tmpl` | db1, db2, app1 | Sentinel, quorum 2 of 3, starts watching DB-1 |
| `pgbouncer/pgbouncer.ini.tmpl` | (app1, app2, sip1, sip2) | **Optional, OFF at Level 1.** Not installed; the services use 127.0.0.1:5432 and PostgreSQL allows `max_connections` 300 |

DB-1 and DB-2 files differ only in the server's own name and address.

## Render and check

Use **HAProxy 3.2 LTS or later** on each database client. The listeners
start each server [fully down](https://docs.haproxy.org/3.2/configuration.html#5.2-init-state)
and ignore saved server state. They accept connections only after two
successful role checks. A restart can briefly interrupt new connections.
Do not remove these directives to satisfy an older parser. With the
default initial state, the first write can go to the replica.

```sh
python infra/ha/render.py --inventory infra/ha/inventory.example --node db1 \
    --template infra/ha/data/patroni/patroni.yml.tmpl --out /tmp/patroni.yml
bash infra/ha/data/check_syntax.sh      # INVENTORY=<folder> for a real inventory
python -I backend/tests/unit/test_infra_ha_data.py
```

`check_syntax.sh` renders every template for every server above into a
temporary folder, then runs `haproxy -c`, `patroni --validate-config`, a
3-second throw-away start of `redis-server` and Sentinel (unix socket only,
dummy secrets), a YAML parse (if PyYAML is present) and an INI parse. A
program that is not installed prints `SKIPPED: <program> not installed`.

Start all three etcd members before validating Patroni. Its validator
checks reachability. A healthy etcd HTTP endpoint alone does not establish
that the [Patroni etcd3 driver](https://patroni.github.io/latest/yaml_configuration.html#etcdv3)
can use the v3 gateway. Keep `enable-grpc-gateway: true` in the YAML file
on every voter. With `--config-file`, etcd ignores other flags and settings
from the environment. Keep client and peer ports on the isolated private
network. Check each voter locally before creating the database pair.

```sh
curl --fail --silent --show-error --max-time 5 \
  -H 'Content-Type: application/json' -d '{}' \
  http://127.0.0.1:2379/v3/cluster/member/list |
  python3 -c 'import json, sys
members = json.load(sys.stdin)["members"]
if (len(members) != 3 or {m.get("name") for m in members} != {"db1", "db2", "app1"}
        or any(m.get("isLearner", False) for m in members)):
    sys.exit("Expected all three named voters")
print("All three voting members listed")'
```

An HTTP 404 on the membership request blocks startup even if `/health`
returns 200. Also verify all members are healthy and the cluster can elect
a leader. Keep this check separate from read-only YAML validation.

## Secrets: where each program gets them

No rendered file holds a secret. The install step writes these files on the
server; the inventory names only their paths.

| Program | File (inventory name) | Read through | Lines in it |
|---|---|---|---|
| Patroni | `PG_PATRONI_ENV_FILE` | systemd `EnvironmentFile=` | `PATRONI_SUPERUSER_PASSWORD`, `PATRONI_REPLICATION_PASSWORD`, `PATRONI_REWIND_PASSWORD`, `PATRONI_RESTAPI_USERNAME`, `PATRONI_RESTAPI_PASSWORD` |
| PostgreSQL TLS | `PG_TLS_CERT_FILE`, `PG_TLS_KEY_FILE` | `ssl_cert_file`, `ssl_key_file` | certificate and key (key mode 0600, owner postgres) |
| Redis replication | `REDIS_SECRETS_FILE` | `include`, last line | `masterauth <app>` |
| Redis accounts | `REDIS_SECRETS_FILE` with `.acl` appended | `aclfile` | `user default reset on ><app> ~* &* +@all` and `user <REDIS_CHECK_USER> reset on ><check> -@all +ping +info` on separate lines |
| Sentinel | `SENTINEL_SECRETS_FILE` | `include`, last line | `sentinel auth-pass <REDIS_MASTER_NAME> <app>`, `requirepass <sentinel>`, `sentinel sentinel-pass <sentinel>` |
| HAProxy | `HAPROXY_DATA_ENV_FILE` | systemd `EnvironmentFile=` drop-in; HAProxy expands `$TALKY_REDIS_CHECK_PASS` | `TALKY_REDIS_CHECK_PASS=<check>` (letters and digits only) |
| PgBouncer (off) | `PGBOUNCER_AUTH_FILE` | `auth_file` | `"user" "SCRAM-SHA-256..."` lines |

On both DB hosts create the two Redis files together, owned by redis with
mode 0600. Use the same application password for the default user,
replication and Sentinel's connection to Redis. Choose separate passwords
for the health check and Sentinel itself. Keep the literal `>` before
each ACL password. Replace the placeholders including their angle brackets.
The check user must have a different name from `default`.

Redis 7 ignores `requirepass` with an [external ACL file](https://redis.io/docs/latest/operate/oss_and_stack/management/security/acl/).
Keep both users exclusively in that file. A user in an include can be
copied into the main file during `CONFIG REWRITE` and then prevent startup
as a duplicate. For an existing lab installation, stop one replica at a
time, preserve the current replication target and data, and remove any
old inline user and `requirepass` lines from both configuration files.
Verify authenticated access and replication after a rewrite and restart
before proceeding to the other member.

**Sentinel rewrites its own live file at start and after every
failover, and Redis rewrites its file when Sentinel sends `CONFIG REWRITE`:**
from then on the live files on the server hold the passwords (Redis 7.0.15
showed this in the throw-away start). Keep both owned by redis, mode 0640 or
stricter, and reinstall a rendered file only on purpose, with the program
stopped.

## Today's tuning, carried

From `backend/deploy/infra/compose.prod.yml`:

- PostgreSQL flags into Patroni's parameters: `shared_buffers` (`PG_SHARED_BUFFERS`), `effective_cache_size` (`PG_EFFECTIVE_CACHE_SIZE`), `work_mem` (`PG_WORK_MEM`), `maintenance_work_mem` (`PG_MAINTENANCE_WORK_MEM`); fixed: `random_page_cost` 1.1, `wal_compression` on, `idle_in_transaction_session_timeout` 300s, `log_min_duration_statement` 500, `log_lock_waits` on. The example values equal today's; raise the memory ones to the DB servers' real memory.
- `POSTGRES_INITDB_ARGS --data-checksums` into Patroni `initdb`; `stop_grace_period` 60 s into `pg_ctl_timeout: 60`.
- Redis flags into `redis.conf` include `appendonly` yes, `appendfsync` everysec, `maxmemory` (`REDIS_MAXMEMORY`) and `maxmemory-policy` noeviction. The default ACL user provides the application password previously set by `requirepass`.
- Not carried (Docker only): `shm_size`, `mem_limit`, `oom_score_adj` (set `OOMScoreAdjust=` in the unit if wanted), the json-file logging, the 127.0.0.1-only port publishing (replaced by the private address plus TLS).

New on the pair: `max_connections` 300, the WAL archive lines of
`scripts/database/pitr.py archive-settings` (`PG_WAL_ARCHIVE_DIR`, `wal_level`
replica, `archive_mode` on, `archive_timeout` 60), `use_pg_rewind`, `ssl` on,
`hostssl` from `PRIVATE_CIDR` only, `notify-keyspace-events Ex`. Replication
is asynchronous; `SYNC_REPLICATION=true` turns on Patroni `synchronous_mode`
(not strict). Other names: `PG_CLUSTER_NAME`, `PG_BIN_DIR`, `PG_DATA_DIR`,
`PG_SUPERUSER_NAME`, `PG_REPLICATION_USER`, `PG_REWIND_USER`.
The socket admits the Patroni administrator by peer identity and a separate
`PG_BACKUP_USER` by SCRAM. Use the backup login from `scripts/database/roles.py`.
Set `TALKY_PG_USER` to that name and `TALKY_PG_DB` to the selected database
in `/etc/talky/db-backup.env`. Point `PGPASSFILE` at a root-owned file
with mode 0600 and a matching local socket entry. Supply the verified principal
in the protected environment. Test the login under the backup unit's identity
on both nodes before enabling its timer.

## Install-time steps these files rely on

- Redis: keep clients disconnected during initial setup. Both servers start as masters. On a fresh DB-2 run `REPLICAOF <DB-1 private address> 6379` then `CONFIG REWRITE`, check `connected_slaves:1` on DB-1 and `master_link_status:up` on DB-2, then start the three Sentinels. Set `vm.overcommit_memory=1` (Redis warns without it).
- HAProxy: add `-f` for this file to the unit and the `EnvironmentFile=` drop-in.
- etcd: start with this file only (`ETCD_CONFIG_FILE`). Create `PG_WAL_ARCHIVE_DIR` owned by postgres on both DB servers. Provision fresh database hosts without a distribution-managed cluster. Stop if the data directory is populated or another PostgreSQL service owns the port.

## Redis role changes

HAProxy refuses new Redis connections for the first five seconds of each
worker's life, including a reload. This gives both servers time to respond
to the staggered one-second checks before a new worker chooses a target.
After that, exactly one server must pass the authenticated master check.
A returning primary can still report itself as writable until Sentinel
reconfigures it. If both pass, new clients must retry. A fresh worker has
no previous selection to rely on.

These checks only reflect roles reachable from that proxy. They cannot
fence a partitioned primary or revoke a connection until its server fails
health checks. Isolate the former primary from application traffic during
recovery. Keep Sentinel and replication traffic available. Confirm that
the voters agree, the returning member is a synchronized replica and both
proxies reach the same writable member before restoring admission. If the
voters report [TILT](https://redis.io/docs/latest/manual/sentinel/), check
clock corrections and stalled processes before relying on election times.
Repeat the [Redis drill](../../../docs/ha/drill-redis-failover.md) after
any proxy or Redis configuration change.

## Database recovery target

Aim for a successful write through the unchanged application listener
within about 30 seconds of losing the primary. A 30-second lease alone
can consume this entire interval. New clusters use a 20-second lease,
a 5-second loop and a 7-second retry timeout. These satisfy
[Patroni's timing rule](https://patroni.github.io/latest/dynamic_configuration.html)
(`5 + 2 * 7 <= 20`). HAProxy checks the primary every second and requires
two positive checks. The shorter retry period makes a prolonged network
stall more likely to trigger a demotion.

Check the active values with `patronictl show-config`. Rerendering the
bootstrap file does not change an existing cluster. Measure the full
[promotion and rejoin](../../../docs/ha/drill-db-primary.md) under load,
including a brief network interruption that should leave the leader in
place. Record any missed target before accepting a site.

## Not proven without real servers

- On each client validate the installed proxy with the full configuration. Test a cold start and a restart while one primary is absent. Use fresh connections to verify that the reachable database is writable and Redis reports `role:master`. Confirm that the check account can run the role probe and cannot write. Validate PgBouncer separately if enabled.
- Failover time under load, split brain, the HAProxy stickiness while an old Redis master returns, MTU on the private network, and the pools reconnecting after `shutdown-sessions`.
- etcd and the Patroni REST API speak plain HTTP on the private network; no Patroni watchdog is configured.
- The WAL archive is local to each DB server, so after a failover it is split across the two.
