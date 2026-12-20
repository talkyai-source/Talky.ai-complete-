# Move calls and DNS

**Before the window** — Require the [lab report](lab-phase1.md), working data pair, private route, both APP instances, six successful drills, certificates on both hosts and approval from the operator and the carriers. Lower the API TTL several days ahead. Preserve the old DNS records, carrier routes and previous configuration. Keep both stacks on the same data pair. Verify capacity for single-host operation and the public and private moving addresses.

## Prepare the media and the applications

Use an explicit verified operator identity in `TALKY_MEDIA_PRINCIPAL_ID`. On the machine holding the original files, set the original media roots and the reviewed destination. Start each block at the repository root with the backend environment. The first Python command only inspects local media. During a write freeze take a fresh backup, review the preview and copy. Resolve every skipped or failed record before switching its workload. The cleanup lock alone cannot stop new calls or uploads.

```bash
cd backend
python scripts/copy_local_media_to_object_storage.py --include-staff
python scripts/copy_local_media_to_object_storage.py --include-staff --apply
cd ..
```

Verify recordings, voice notes, support downloads and authenticated document decryption from both APP hosts. The document path is stable across the switch. Set `NUMBER_REQUEST_DOCUMENTS_BACKEND=s3` on both applications, the retention worker and the backup environment after the ciphertext copy is proven. Preserve the original files during the rollback period. Optional `--delete-local-after-verify` belongs only to an explicitly approved copy with verified remote readback and no outstanding holds. Cleanup of already migrated sources is a separate retention decision.

Set `TALKY_MULTI_SERVER=true` and a unique `POD_ID` matching each node. Configure shared Redis, object storage, verified database sessions and the shared limiter. Set `TELEPHONY_STATE_BACKEND=redis`, `TELEPHONY_STANDBY_RETRY_FOREVER=true`, `TELEPHONY_OWNERSHIP_STRICT=true`, `TELEPHONY_STANDBY_CALL_ROUTE_GATE=true` and `TELEPHONY_PJSIP_APPLY_MODE=reconciler`. Enable machine-local recording spool recovery. Use one voice worker. Point ARI to the Asterisk moving address and the gateway media setting to this APP's private IP. Enable `ASTERISK_ARI_REBIND_ON_RECONNECT` after the lab test. Compare the required shared settings using [the release procedure](deploy-by-role.md).

Deploy the matching gateway binary on each APP. Verify its service reads `TALKY_MULTI_SERVER=true` before starting any calls. In this mode the gateway sends RTP from the UDP socket it advertises to Asterisk. This preserves the beginning of playback while strict source checks remain enabled. RTCP uses a separate socket. Single-server installations retain the original transmit socket.

### Check each application setting before enabling traffic

Use the private backend environment for application settings. Keep the node identity, roles, singleton assignment and `TALKY_DEPS_MODE=network` in the role file. Inspect effective settings without printing values. A successful production start checks only part of this list.

| Area | Setting on both APP hosts | Evidence to collect in the lab |
|---|---|---|
| Dependencies | Set `DATABASE_TLS_REQUIRED=true` and `DATABASE_REQUIRE_RESTRICTED_ROLE=true`. Use the CA-verified database connection and a restricted runtime role from the [data move](move-1-database.md). Supply authenticated `REDIS_URL` and `RATE_LIMIT_STORAGE_URI` pointing at the intended shared service. | Check the runtime role and TLS session, then verify that a request counted on one host consumes the same limit on the other. |
| Database connections | After the network latency comparison, set `PG_ADAPTER_REUSE_CONNECTIONS=true` for bounded adapter reuse. Keep the old path available for rollback. | Check peak connections during a scheduled job and verify that two successive tenants see only their own data. |
| Documents | Use `NUMBER_REQUEST_DOCUMENTS_BACKEND=s3` and identical bucket, endpoint, encryption and access settings. | Write encrypted content on one host, verify it on the other, then check retention on test data. |
| Recordings | Set `RECORDING_SPOOL_MACHINE_LOCAL=true`. Give each host a separate persistent spool and checkpoint directory. | Restart a former owner as standby and verify its local backlog drains. Transfers that still need call control stay with the owner. |
| Dashboard actions | Set `ASSISTANT_PROPOSALS_BACKEND=redis`. Pending previews expire after 30 minutes. | Preview on one host and apply on the other. Verify that a repeated application cannot claim it again. |
| Demo starts | Set `ASK_AI_SHARED_BUDGETS=true` and identical `ASK_AI_STARTS_PER_DAY`, `ASK_AI_STARTS_PER_IP_PER_DAY` and `ASK_AI_STARTS_PER_IP_PER_HOUR` on both nodes. | Alternate hosts, verify each shared ceiling and check that an unavailable counter refuses a start. |
| Dashboard concurrency | For one dashboard process per host, `CAMPAIGN_TEST_MAX_CONCURRENT=4` and `ASK_AI_MAX_SESSIONS=10` preserve the original combined limits of eight and twenty. Divide provider `_MAX_CONCURRENT` settings and the per-process `ASK_AI_MAX_SESSIONS_PER_IP` allowance within the approved budget. | Measure both hosts under load. These concurrency limits are local. Account for every process and repeat the calculation if worker counts change. Leave owner-only phone capacity unchanged. |

On any failed check, keep the pair out of service. Preserve the previous private settings and return to the last verified combination before repeating the checks.

## Prepare the phone hosts

Stage fresh SIP configuration separately on each host. Check the private ARI users and platform contact includes on the destination. Keep them outside the rendered output. Review transport names, codec support, RTP interfaces, the existing inbound context and reconciled trunks with an operator. The setup script covers the node configuration. Provision the reviewed dialplan and system packages separately. Reconcile both machines before either address can move.

```bash
bash infra/ha/phone/sip/setup-asterisk-ha.sh "$INVENTORY" "$SIP_NODE" "$NEW_STAGE"
```

Use [the edge pair](../../infra/ha/phone/edge/README.md) and [the address checks](../../infra/ha/phone/keepalived/README.md). Enable exactly one registrar for each line. The default places the registration material on the edge hosts and needs approval. The alternative registers through the edge from Asterisk. Confirm the actual carrier accepts the selected arrangement. Install the carrier signaling and media allow-lists before exposing a listener. Verify the current registration view, trunk status writer and media paths. Keep live registration suppressed until the old host releases the line.

## Cut over

1. Pause dialing and inbound admission. Obtain external confirmation of the freeze and verify zero calls. Keep the old server available for rollback. Stop its call process gracefully and confirm its Redis lease is released. Stop old provider registrations and singleton jobs.
2. Start the first APP and confirm the lease, healthy ARI connection and a 200 owner response. Start the second APP and confirm it reports standby with 503. Only one APP can own the phones. Verify both dashboard targets, real client IP, TLS and the balancer health checks.
3. Move the carrier route to the edge public address and API DNS to the application balancer. Verify registrations without duplicate contacts. Confirm the active edge can use its relay and the active PBX sees each contact as available after a fresh carrier reply, as in the [edge drill](drill-sip-edge.md). Make approved inbound and outbound calls on each line. Check audio both ways, billing, hangup settlement, recordings, dashboard and new jobs.
4. Resume traffic gradually. Record convergence, failures and the decision. Retain the previous server idle for two weeks and take a final backup before retiring it.

**Abort** — Freeze traffic again. Route DNS and carriers back. Disable new registrations and stop both new call processes and singleton jobs before restarting their previous equivalents. Confirm the old server alone holds the lease and the applications still share the same primary. Verify both directions before resuming calls. There is no second data copy during this reversal.
