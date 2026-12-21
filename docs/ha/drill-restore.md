# Prove a point-in-time restore

**Scope** — Use a separate isolated machine with an empty destination, an unused loopback port, the matching PostgreSQL major version and sufficient private scratch space. Prevent restored application jobs from reaching external services. Use the backup operator's protected environment. Keep live directories and service units out of the recovery path.

1. Select a verified physical base backup and a UTC target time between two known test transactions. Include a previous promotion when testing a new timeline. Record the expected marker before the target and the marker that must be absent afterward. Verify the base receipt, the archive's source and the decryption passfile through the existing [recovery guide](../../scripts/database/PITR.md).
2. Decrypt archived WAL from the pinned mount into a new directory. Use a new destination and new receipt file for every attempt. Start the restored copy on the isolated machine. Keep the receipt private.

```bash
python scripts/database/wal_offhost.py restore --destination "$RUN/wal"
python scripts/database/pitr.py restore --base-backup "$BASE" --archive-dir "$RUN/wal" --target-data-dir "$RUN/recovery" --target-time "$TARGET_UTC" --port "$UNUSED_PORT" --start --receipt "$RUN/recovered.json"
```

3. Verify the correct database, timeline, version, schema heads, sample tenant counts, forced tenant isolation and both marker expectations. Validate an encrypted document against its companion and a recording against the matched object version. Confirm no application traffic is reaching the recovered database. Measure elapsed time and calculate the recovery point from the acknowledgements.
4. Stop the isolated copy. Only after verification, publish the protected receipt atomically to the path configured by `TALKY_RESTORE_RECEIPT`. The monitor requires `operation=pitr_restore`, a started and recovered instance, target-time mode and a completion timestamp less than 35 days old. Preserve the test record including the marker checks separately.

**Pass** — The expected markers and row checks agree, recovered files are readable and there is no WAL gap. **Abort** on a missing segment, a prepared-only directory, an unexpected marker or a failed verification. Quarantine the failed copy and retain all source archives. Keep the prior successful receipt until a complete drill succeeds.
