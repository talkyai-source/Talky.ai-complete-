# Drill an application loss

**Scope** — Use isolated traffic and a spare line. Check that the surviving node can carry the load. Record both names, release SHAs, UTC, owner response codes, current lease and the public health result. Verify both APP listeners are initially eligible.

```bash
python backend/scripts/ha/phone_lock_holder.py --env-file "$SERVICE_FILE"
python backend/scripts/ha/role_status.py status --env-file "$SERVICE_FILE" --node "$APP_NODE"
bash backend/deploy/roles/verify-role-timers.sh
```

1. Drain the standby in the lab, confirm the balancer removes it and check dashboard and call control through the survivor. Bring it back and wait for a healthy standby response. Confirm a single shared rate limit across both APPs.
2. During an approved interruption of the owner, observe the remaining process acquire a new lease and establish ARI. Confirm standby call routes fail before any mutation. Place an approved spare-line call and check the audio, settlement and recording. Record the measured interval to the first successful new call.
3. Return the old process. Confirm it stays in standby, the balancer admits it, both role heartbeats are recent and machine-local pending recordings drain. If the singleton was lost, verify the voice job is running in exactly one place before moving its assignment.

## Loss of call control alone

In a separate lab run interrupt only the owner's ARI path. The call process
retries its Asterisk connection. Redis renewal is independent and can keep
the lease while ARI is unreachable. A 200 from `/api/v1/healthz/owner`
reports ownership. Confirm ARI connectivity separately using the adapter
and a live Stasis application check. Record both states on each host.
If call control cannot recover, freeze admission and account for existing
legs before draining and stopping the impaired owner. Confirm its process
is stopped and its lease has expired or been released before admitting
traffic on the surviving process. Check the active call ledger again after
the previous heartbeat expires.

**Pass** — One owner, no duplicate calls, each failed node visible in monitoring, both hosts restored and no unexplained ledger rows. **Abort** on two owners, a stuck call lease or lost evidence. Freeze admission, isolate the unhealthy process and recover a single confirmed owner. Do not delete the Redis lease manually.
