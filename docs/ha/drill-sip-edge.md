# Drill the SIP edge

**Scope** — Use the approved spare line only. Confirm both edge configurations have passed syntax checks on the installed versions. Verify private carrier inventories match, strict media source checks are enabled, and signaling and audio allow-lists are current.

1. Record the two edge addresses, the active sharing tag, the registration and both reduced health reports. Verify a single registration and a spare-line call in each direction.
2. Interrupt the active edge under supervision. Confirm the public and private addresses move together, the former holder stops registering and the new one is the sole active registrar. Measure registration convergence. Check that carrier-facing headers expose no private topology and no unsupported source can route calls.
3. Check that OpenSIPS reports one enabled local relay on the new holder. On the active PBX, run `pjsip show endpoint <test-endpoint>` in the private Asterisk console. Wait for a fresh OPTIONS reply through the new edge and confirm the intended contact shows `Avail`. A carrier can accept registration while Asterisk still refuses to originate. Record elapsed time from the interruption to address transfer, registration, contact availability and the first successful calls separately. Keep contact details out of the report.
4. Repeat the audio and registration test with fresh call evidence on the new edge. The registration probe supports edge registration mode. For Asterisk registration inspect the carrier and active Asterisk contact through the private proxy instead.

```bash
python infra/ha/phone/lab/lab.py spare-line --confirm-spare --calls "$RUN/calls.json" --receipt "$RUN/edge.json"
```

Confirm that the carrier actually sees the PBX's qualify OPTIONS on each
edge. Verify one public Via and no private Route or Contact. Match the
carrier reply to the original request. For a forwarded REGISTER check
that the carrier sees one public Contact across renewal and removes it
after the zero-expiry request. Keep the alternate registrar disabled.

**Pass** — One address pair, one registration, an available contact and two intelligible calls through the new route. Record lost in-progress sessions separately. Local dialog and relay state can be lost on failure. **Abort** on split address ownership, duplicate contacts, leaked topology, a route that stays unavailable past the recovery target or silence. Suppress registration, fence the failing node, restore both addresses together and verify the previous path before testing again.
