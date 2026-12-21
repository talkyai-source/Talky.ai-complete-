# Roll out one application revision

The controller updates two dedicated application nodes. Database, SIP and edge software have separate maintenance windows. Run only on a reviewed controller with its own clean, pushed revision. Require operator approval for the exact release and a documented recovery plan. Preinstall the trusted host helpers on both nodes, the role-based units, certificate material and the reviewed Python environment. A dependency change needs a separate tested environment replacement first.

## Inventory and preflight

Set `TALKY_ROLE_TOPOLOGY` to an external file with five whitespace-separated columns per host. Give the unique server name, pinned SSH alias, comma-separated roles, private IP and singleton choice. Only the application pair participates in this rollout. An example follows.

```text
app1 app1-host app 10.10.1.31 yes
app2 app2-host app 10.10.1.32 no
```

Each alias must have a confirmed host key. Limit delegated permissions to the reviewed operations. Match the role files, host names, Redis owner prefixes, drain path and load balancer listener. Ensure `TALKY_LB_SETTLE_SECONDS` exceeds the provider's unhealthy and recovery thresholds. Confirm eligibility in the balancer console independently. Review enough storage for the staged candidate and rollback binary, a successful recent restore and the public checks for the other host.

```bash
bash deploy_by_role.sh --ref "$REVISION"
```

The plan resolves a full local commit and validates the topology. The apply phase additionally verifies the frozen commit and controller against the main branch, compares one-time salted fingerprints and requires all six mandatory settings. The two local owner probes and Redis must agree. Check both roles have zero unexpected gateway sessions and no outstanding emergency maintenance.

## Maintenance sequence

1. Prepare both copies and test the gateway before any checkout. If the migration heads differ, invoke the migration service once on the singleton with the candidate migration files, then verify the older application against the resulting schema. Keep the operator-only migration environment separate from runtime services.
2. Drain the standby at its balancer health listener and wait for removal. Change its revision and gateway while its processes are stopped. Confirm liveness, dependency and local readiness, process versions, timers and standby status before returning the host to the balancer.
3. The lock transfer has its own short-lived evidence. A separate operator freezes new inbound calls and outbound starts, then supplies a private JSON file with `kind` equal to `phone_owner_transfer`, the full `candidate` hash, `from` and `to` node names, true `inbound_frozen` and `outbound_frozen` values, UTC `approved_at` and `expires_at` timestamps at most 15 minutes apart, and a fresh 32-character lowercase hexadecimal `nonce`. The controller reads the file after the first host returns. An expired or missing approval stops progress. Never infer a freeze from an empty call list.
4. The owner checks two fresh observations of gateway sessions, Asterisk channels, Redis leases and database calls. When all four are zero it consumes the nonce and gracefully stops the call service. The updated peer must acquire the actual lease and reconnect. No step writes or deletes the lease directly.
5. Drain and update the previous owner. Verify both green balancer targets and exactly one connected owner. Release the external freeze only after operator confirmation.

```bash
bash deploy_by_role.sh --ref "$REVISION" --move-approval "$MOVE_APPROVAL" --apply
```

**Abort** — Keep the healthy node serving. Before any migration, a failed switch can restore that node's recorded previous release after rollback verification. After a migration hold the faulty target drained and repair forward. If ownership is uncertain, keep the external freeze, check the actual lease and ARI state, and re-establish exactly one healthy owner. Inspect the drain file and the service state before retrying. Keep the signed release record and evidence from both nodes.
