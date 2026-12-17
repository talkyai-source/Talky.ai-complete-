# Move the database and Redis

**Boundary** — The current application remains the only traffic source during this move. Reserve a call-free maintenance window with the operator present. The time estimate must come from a full-sized rehearsal. A change of PostgreSQL major version requires a dump and restore. Do not attach an old data directory to a newer server.

## Prepare and rehearse

1. Validate the private route from the current application host. Build both PostgreSQL 16 nodes, Patroni, Redis, Sentinel and the third quorum vote on the first APP. Follow [the pair guide](../../infra/ha/data/README.md). Install the local HAProxy listeners on database clients. Keep read routing off. The connection cap is 300. The seven services on each APP total 58 pooled connections plus up to 28 adapter sessions. Reserve 20 application and 16 phone sessions for other work and 40 more for replication, recovery and operators. The resulting upper estimate is 248 connections. Use a direct connection for cleanup's session lock.
2. Check rendered configuration on the actual hosts. A missing program in the syntax report leaves that check open. Confirm replication, WAL archiving, the Redis expiry notification setting and the local dependency probe. Use named libpq services in a private file, with credentials in a separate protected passfile. Use certificate verification and a dedicated administrator service pointing at the target's `postgres` database.
3. Run the read-only preflight and role plan. Supply actual capacity in bytes and new protected receipt paths. Review every warning. Require distinct cluster IDs, compatible client and server versions, sufficient free space, a matching schema, no existing destination and reviewed grants.

```bash
INVENTORY="$INVENTORY" bash infra/ha/data/check_syntax.sh
python scripts/database/preflight.py --service-file "$SERVICES" --source-service source --target-service target --database "$NEW_DB" --capacity-bytes "$CAPACITY" --receipt "$RUN/preflight.json"
python scripts/database/roles.py plan --database "$NEW_DB"
```

4. On isolated data compare the old and new adapter paths using `TEST_DATABASE_URL`, then repeat across the private network with TLS. Record median, p95 and event-loop delay. Reject a call latency regression. Rehearse the complete checked load and [recovery drill](drill-restore.md), including a transfer of the encrypted document companion. A logical dump alone does not support point-in-time recovery.

```bash
python backend/scripts/measure_adapter_latency.py
```

## Freeze and copy

Pause inbound admission and dialing. Confirm all gateways, Asterisk legs, Redis leases and database calls have reached zero. The observation tool is read-only and cannot freeze traffic. Stop all remaining writers, job timers and queues. Keep the old primary intact, isolated from writes. Record the source schema head and the source and target cluster IDs from preflight.

```bash
python backend/scripts/observe_release_quiescence.py --env-file "$SERVICE_FILE"
bash backend/deploy/db-backup.sh
```

Use the source host's reviewed backup environment. Require the verified administrator snapshot, data checks and a valid checksum. Transfer the flat custom-format dump, its checksum and the encrypted companion when required. Verify the digest independently against the one recorded at source. Preserve the original path referenced by the checksum on the isolated receiving host. Allow private staging space for a second copy. Use a new database name and a fresh receipt. Supply each approved migration head separately if there is more than one.

```bash
python scripts/database/cutover.py --service-file "$SERVICES" load --service target --database "$NEW_DB" --dump "$DUMP" --expected-sha256 "$APPROVED_SHA256" --source-cluster-id "$SOURCE_ID" --target-cluster-id "$TARGET_ID" --expected-head "$HEAD" --receipt "$RUN/load.json"
python scripts/database/roles.py --service-file "$SERVICES" verify --service target --database "$NEW_DB" --receipt "$RUN/grants.json"
```

Require `loaded_and_verified`, matching counts and heads, forced tenant isolation and successful least-privilege checks. Handle ordinary database login provisioning with the protected inputs to `roles.py apply`. The schema owner belongs only in `/etc/talklee/secrets/migration.env`. Test separate runtime, backup and migration logins. Keep any failed target isolated for investigation. Never retry into a partially restored database.

## Switch and verify

Transfer Redis state under the same freeze using the reviewed snapshot and replication procedure. Confirm the queued work, TTLs and tenant keys agree with the source and no old lock survives as a live owner. Point the existing server at its local HAProxy listeners. Use verified database TLS through loopback with `sslmode=verify-ca` and the trusted CA, `DATABASE_TLS_REQUIRED=true`, `DATABASE_REQUIRE_RESTRICTED_ROLE=true` and `TALKY_DEPS_MODE=network`. Configure the authenticated Redis URL for every service and `notify-keyspace-events Ex` on Redis. Restart the processes to clear schema caches. Verify real reads, test-tenant writes, job processing, restore evidence, the new backup timer and dependency readiness before admitting calls.

Configure the selected backup role on both database servers in `/etc/talky/db-backup.env`. Use the private Patroni listener and local PostgreSQL socket. The default role is primary. Follow the [socket login instructions](../../infra/ha/data/README.md) for `TALKY_PG_USER`, `TALKY_PG_DB` and `PGPASSFILE`. Verify that the selected principal can read every protected table in a dump. Match the archive directory to the inventory. Enable physical backups and monitoring only after setting up their service file, passfile and capacity. Keep the encrypted off-host destination pinned to its actual source and filesystem type. Create its dedicated `wal` directory on a mount supporting exclusive hard links. Ship from both nodes, preserve conflict evidence and test recovery across a promotion.

**Abort** — While the write freeze still holds, point the application back to its preserved local database and Redis, restart and verify before resuming calls. Once any new production writes are admitted, an old database can lose those writes. Keep the new pair authoritative and recover forward.
