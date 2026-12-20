# Drill the Asterisk pair

**Scope** — Use the lab with a spare line, no live registrations and no production routes. Record both node states, the lease, ARI identity and active channel count. Confirm recent reconciliation on both hosts and only one holder of the moving private address. Verify the ARI login through that address. Check the [gateway media source](lab-phase1.md) separately for each PBX.

```bash
python infra/ha/phone/lab/lab.py move --receipt "$RUN/ari-move.json"
```

Start the observer on the APP owner. After its baseline, perform the approved lab failover. Watch the address leave the first node and appear only on the second. Confirm the connected call process sees a new ARI entity. Check the ownership lease on the APP, one trunk-status writer and the new active host's registration state. Confirm the intended contact is available after a fresh carrier OPTIONS reply immediately before dialing. Verify a new call in each direction.

Repeat with one active test call. A missing channel on the replacement cannot prove that the original call ended. Check that neither recovery nor the local watchdog sends a hangup for that call to the replacement. Include the media channels and any transfer legs. Keep a charge or reservation pending if the original PBX cannot confirm termination. Reconcile the original records and verify exactly one settlement before signing off.

**Pass** — The moving IP has one holder, fresh calls have audio both ways and each interrupted call settles once. Record the outage and any unfinished recordings. **Abort** if both hosts advertise the address, the old holder keeps it after transfer, ARI stays attached to the wrong host, the inventory is stale or settlement is uncertain. Freeze routes, isolate the bad participant, re-establish the last verified holder, reconcile both and repeat the checks.
