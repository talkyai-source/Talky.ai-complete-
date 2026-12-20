# Two-host lab acceptance

Use isolated hosts, a spare carrier account with exclusive registration and a test destination. Remove access to live trunks and production data. Keep the gateway control API on loopback. Run each probe with a fresh receipt path in a protected directory. The installer, firewall and any address movement remain operator steps.

1. On the future SIP host connect only the lab extension to `Stasis(talky_lab_echo,lab-echo)`. Start the matching voice gateway build on the other host with `TALKY_MULTI_SERVER=true` in its environment. Permit the configured UDP media ranges in both directions. Set the ARI host to the private test address, load its login from the protected environment, set the gateway's private RTP address and put the expected Asterisk source in `TALKY_LAB_RTP_SOURCE_IP`. Use the backend virtual environment. Start the probe before making a test call.

```bash
python infra/ha/phone/lab/lab.py echo --confirm-spare --port 32000 --receipt "$RUN/echo.json"
```

The probe bridges that lab channel to external media and opens a gateway echo session. It checks the reported source, session identity and at least 50 packets in each direction, then closes the resources it created. Keep strict RTP enabled. Confirm that the gateway sends from its advertised media address and port and that the caller hears the beginning of the first word. The caller must separately confirm audible, intelligible echo. Silence, mismatched addresses and discarded audio block the move. End the call before the next step.

2. On the test edge use the [edge configuration](../../infra/ha/phone/edge/README.md) and verify one registration. Place one inbound and one outbound call through it. Record both parties' audio confirmation and the route observed in the carrier and application traces. Supply a private JSON object with `spare_line_only` set to true, `aor` matching `TALKY_LAB_AOR` and exactly two `calls`. Each entry contains `direction`, a distinct lowercase SHA-256 `call_digest`, `ended_utc` and true values for `answered`, `via_edge`, `heard_at_origin` and `heard_at_destination`. Use `inbound` and `outbound`. The check joins the operator's evidence to the current local registration and requires both calls within 30 minutes. It never dials.

```bash
python infra/ha/phone/lab/lab.py spare-line --confirm-spare --calls "$RUN/calls.json" --receipt "$RUN/registration.json"
```

3. On the APP owner point `ASTERISK_ARI_HOST` at the moving private address and name the subscribed application in `ASTERISK_ARI_APP`. Enable reconnect rebinding. Start the probe, wait for the baseline and perform the approved address move. The second Asterisk must have a different entity ID. Confirm it serves the same app and the local call process reports connected twice. Repeat a call with two-way audio. Record the elapsed time, any lost calls and any old sessions still present.

```bash
python infra/ha/phone/lab/lab.py move --timeout 300 --receipt "$RUN/move.json"
```

4. On the interim host use a controlled test listener with an explicit temporary ACL for its private address. The regular balancer health listener only admits its own host and the balancer. Set `TALKY_LAB_PRIVATE_IP`, `TALKY_LAB_HEALTH_PORT` and `TALKY_LAB_PUBLIC_NAME`. Test reachability and the certificate through the lab balancer. Remove the temporary ACL after the check. If the interim server lacks a private route, arrange and verify the encrypted link before moving data.

```bash
bash backend/deploy/roles/lab_checks.sh
```

Test a WebSocket held idle for more than three minutes, an approved 50 MB sample upload and correct client attribution behind PROXY protocol. Capture the witnessed end-to-end call across all tiers. On failure keep the lab isolated, return the spare account to its former test registration and defer expansion until the missing proof passes.
