# Drill Redis failover

**Scope** — Verify two Redis members, three Sentinel votes, working authenticated HAProxy checks, expiry events and the current APP phone lease. Use only test data. Seed short-lived state and queue work with known identifiers. Record initial TTLs and a complete observation.

```bash
TALKY_DEPS_MODE=network bash backend/deploy/infra/wait-for-deps
python backend/scripts/ha/phone_lock_holder.py --env-file "$SERVICE_FILE"
```

1. Interrupt the primary under supervision. Confirm the standby application never assumes ownership merely because Redis is unreachable. Observe primary election, closure of the former proxy sessions and reconnection of the listeners.
2. Verify the surviving primary is writable. Compare the registered owner with both APP owner probes and the gateway. Check expiry handling with fresh test leases, shared login counts, one-time OAuth state, proposal consumption and campaign caps. Reconcile all pending jobs before releasing test traffic.
3. Return the previous primary as a replica. Verify the Sentinel quorum, current lease renewal, queue depth and heartbeats for each node. Record recovery time and lost writes, including any lock that had not replicated.

## Returning member and cold proxy

On disposable hosts only, delay reconfiguration of the former primary
after the promotion. Give each copy a distinct test marker. Confirm both
still report the master role. Leave one proxy running and restart the other.
Check new connections through both proxies throughout the overlap. Verify
the fresh worker rejects connections during its first five seconds and
that neither proxy admits new sessions while both servers pass the role
check. A read of the old marker is a failure even if writes later recover.

Restore the voters and confirm they agree. Wait for replica synchronization,
then check a new write through each proxy and read it through the other.
Restart the replica using the configuration rewritten by Redis. Verify the
application password, the check user's inability to write, replication and
expiry notifications. Record any interval in Sentinel's TILT mode separately.
Do not reintroduce an unfenced old primary to a live network.

## Loss of an unreplicated phone claim

In the isolated lab, repeat the exercise with an acknowledged claim that
has not yet reached the replica. Sample the two owner endpoints and a
safe test handler on both sides throughout the handoff. Check that only
one application holds the [primary session lock](../../infra/ha/app/README.md)
and that neither can serve from Redis alone. Repeat with an isolated old
Redis primary, an interrupted database session and a paused application
that resumes after its lease expires. Confirm the first queued request to
the expired owner is refused. Check release of its database session and
restoration of a single owner on the current primary.

**Pass** — Exactly one verified owner and one writable primary, listeners process new expiry events and a new test call settles once. **Abort** if both APPs claim ownership, if a stale primary is writable through any proxy or if a job is duplicated. Pause admission and isolate the stale path. Restore quorum and re-establish a single owner without forcing a lease.
