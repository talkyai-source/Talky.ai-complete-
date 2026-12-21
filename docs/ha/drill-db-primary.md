# Drill a database promotion

**Scope** — Start with two healthy members, both local proxies and all three quorum votes. Verify a recent independent backup and a [completed recovery drill](drill-restore.md). Use an isolated test tenant. Record the current timeline, primary, replay lag, last acknowledged write, local database readiness and the starting UTC timestamp.

```bash
INVENTORY="$INVENTORY" bash infra/ha/data/check_syntax.sh
TALKY_DEPS_MODE=network bash backend/deploy/infra/wait-for-deps
```

1. With an approved lab interruption, isolate the primary using the cluster's failover procedure. Record both Patroni views and the time until the other member is writable through HAProxy. Check old sessions close and transient application requests return a retryable result.
2. Require one primary and a successful write and read through every APP proxy without restarting the applications. Compare the last acknowledged test sequence on the promoted member and quantify any missing commits. Asynchronous replication permits a gap. Never silently replay a payment or call.
3. Rejoin the old primary as a replica. Confirm the new timeline and replay position, both health reports, the selected backup service and continuous off-host WAL. Rehearse recovery across the timeline boundary and run the latency comparison again.

**Pass** — One writable primary, automatic client recovery in approximately 30 seconds, an accepted measured recovery point and a healthy replica. **Abort** on quorum loss, two primaries, unbounded retries or missing WAL. Stop test writes, preserve both histories and establish the authoritative timeline before any rejoin.
