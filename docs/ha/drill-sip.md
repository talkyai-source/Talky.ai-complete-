# Drill the Asterisk pair

**Scope** — Use the lab with a spare line, no live registrations and no production routes. Record both node states, the lease, ARI identity and active channel count. Confirm recent reconciliation on both hosts and only one active private address. Check the ARI login and RTP source bindings against the moving address.

```bash
python infra/ha/phone/lab/lab.py move --receipt "$RUN/ari-move.json"
```

Start the observer on the APP owner. After its baseline, perform the approved lab failover. Watch the address leave the first node and appear only on the second. Confirm the connected call process sees a new ARI entity. Check the ownership lease on the APP, one trunk-status writer and the new active host's registration state. Rehearse a lost active call separately with test traffic only. Account for the old call, transfer fragments, charge settlement and the next successful test call in each direction.

**Pass** — The moving IP has one holder, fresh calls have audio both ways and each interrupted call settles once. Record the outage and any unfinished recordings. **Abort** if either side still advertises the address, ARI stays attached to the wrong host or the inventory is stale. Freeze routes, isolate the bad participant, re-establish the last verified holder, reconcile both and repeat the checks.
