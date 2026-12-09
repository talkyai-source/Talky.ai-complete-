# Runbook

Operator playbook for production Talky.ai. For architecture see
[ARCHITECTURE.md](./ARCHITECTURE.md); for deploy steps see
[DEPLOYMENT.md](./DEPLOYMENT.md).

> Production is a single Hetzner box: the API, three Python workers and the C++
> gateway are **systemd units** from the git checkout at `/opt/talky`; Postgres
> and Redis are **docker compose** containers from `/opt/talky/docker-compose.yml`;
> telephony is **Asterisk only**. Reach it with
> `ssh -i ~/.ssh/talky_admin admins@144.76.17.150`.

## Units and their journals

| Unit | Kind | `journalctl` identifier |
|---|---|---|
| `talky-api` | daemon (uvicorn, `--workers 1`) | `talky-api` |
| `talky-dialer-worker` | daemon, `Type=notify`, `WatchdogSec=180` | `talky-dialer` |
| `talky-voice-worker` | daemon, `Type=notify`, `WatchdogSec=180` | `talky-voice` |
| `talky-reminder-worker` | daemon, `Type=notify`, `WatchdogSec=180` | `talky-reminder` |
| `talky-voice-gateway` | daemon (C++), runs as `admins` | `talky-voice-gateway` |
| `talky-migrate` | oneshot, deploy-triggered | `talky-migrate` |
| `talky-cleanup` | oneshot via `talky-cleanup.timer` (03:00 nightly) | `talky-cleanup` |
| `talky-support-jobs` | oneshot via `talky-support-jobs.timer` (every 15 min; no-op while `SUPPORT_ENABLED=false`) | `talky-support-jobs` |
| `talky-healthwatch` | oneshot via `talky-healthwatch.timer` (every 2 min) | `talky-healthwatch` |
| `talky-trunk-status` | oneshot via `talky-trunk-status.timer` (every 15 s) | — |
| `talky.target` | groups API + the three workers | — |

Timer-activated oneshots sitting `inactive (dead)` between runs is the
**expected** state. Reading that as a fault is the most common misdiagnosis on
this box.

## On-call quick reference

```bash
systemctl status talky-api                       # one unit
systemctl list-units 'talky-*' --all --no-pager --plain

journalctl -u talky-api -f                       # follow one unit
journalctl -u talky-voice-worker --since '15 min ago'
journalctl -p err --since '1 hour ago'           # everything at error and above
```

| | |
|---|---|
| **Liveness** | `curl http://127.0.0.1:8000/health` |
| **Readiness** | `curl http://127.0.0.1:8000/api/v1/healthz/ready` |
| **Deep** | `curl http://127.0.0.1:8000/api/v1/healthz/deep` |
| **Workers** | `curl http://127.0.0.1:8000/api/v1/healthz/workers` |
| **Gateway** | `curl localhost:18080/stats` |
| **Datastores** | `docker compose -f /opt/talky/docker-compose.yml ps` |

Every log line is tagged `[req=<uuid>]`. When a user reports a bug, ask for the
`X-Request-ID` response header and grep the journals for it.

`talky-healthwatch.timer` polls `/api/v1/healthz/workers` every 2 minutes via
`backend/deploy/healthwatch.sh` and writes a `HEALTHWATCH CRITICAL` line at
severity `err` when any worker is unhealthy, so `journalctl -p err` catches it.
A non-200 also fails the unit — a second, independent signal.

## Common incidents

### 🔴 API returning 5xx

```bash
systemctl status talky-api
journalctl -u talky-api -n 500 --no-pager
sudo systemctl restart talky-api          # last resort; drains via lifespan
```

If DB- or Redis-shaped, go to the datastore sections below. Check Sentry for
spike grouping.

### 🔴 A worker is dead or hung

The three Python workers are `Type=notify` with `WatchdogSec=180`: a worker
whose event loop stops petting the watchdog is force-restarted, and crash-loops
are capped at 5 starts per 300 s before the unit enters `failed`.

```bash
systemctl status talky-dialer-worker
journalctl -u talky-dialer-worker -n 300 --no-pager
sudo systemctl reset-failed talky-dialer-worker    # after fixing the cause
sudo systemctl restart talky-dialer-worker
curl http://127.0.0.1:8000/api/v1/healthz/workers
```

A unit stuck in `failed` after hitting the crash-loop cap will **not** come back
on its own. `reset-failed` is required.

### 🔴 Postgres unhealthy

Postgres is the compose container `talky-postgres-1` (`postgres:15-alpine`,
bound to `127.0.0.1:5432`).

```bash
docker compose -f /opt/talky/docker-compose.yml ps
docker compose -f /opt/talky/docker-compose.yml exec postgres pg_isready -U talky
docker compose -f /opt/talky/docker-compose.yml logs --tail=200 postgres
```

Common causes:
- Disk full → `df -h`; the data lives in the `postgres_data` volume
- Pool exhausted → `TimeoutError` from asyncpg in the journals; pool config is
  in `app/core/db.py`
- Lock contention → `SELECT * FROM pg_stat_activity WHERE state='active' ORDER BY query_start;`

### 🔴 Redis unhealthy

```bash
(
  set -Eeuo pipefail
  read -rsp 'Redis password: ' REDISCLI_AUTH && printf '\n'
  export REDISCLI_AUTH
  docker compose -f /opt/talky/docker-compose.yml exec -T \
    -e REDISCLI_AUTH redis redis-cli ping
  docker compose -f /opt/talky/docker-compose.yml exec -T \
    -e REDISCLI_AUTH redis redis-cli info memory
)
docker compose -f /opt/talky/docker-compose.yml logs --tail=200 redis
```

After a password change, restart the API so it reloads the URL:
`sudo systemctl restart talky-api`.

### 🔴 Calls not connecting

Telephony is **Asterisk only** — there is no FreeSWITCH, OpenSIPS, Kamailio or
rtpengine process on this box.

```bash
systemctl status asterisk
pgrep -a -f asterisk
systemctl status talky-voice-gateway && curl localhost:18080/stats
sudo systemctl start talky-trunk-status.service   # refresh SIP trunk evidence
journalctl -u talky-voice-worker -n 300 --no-pager
```

Also check the global cap in
`app/domain/services/telephony_concurrency_limiter.py`.

### 🔴 Migration failed during deploy

`deploy_to_server.sh` starts `talky-migrate.service` **before** restarting the
app, so a failed migration blocks the restart rather than shipping code against
an unmigrated schema.

```bash
systemctl status talky-migrate
journalctl -u talky-migrate -n 200 --no-pager
```

Fix forward if you can. If you must go back, see
[DEPLOYMENT.md → Rollback](./DEPLOYMENT.md#rollback) — and read the warning
there about the schema not rolling back with the code.

### 🔴 Auth requests failing

- `JWT_SECRET` must be stable; rotating it invalidates every active session —
  coordinate a window
- Lockouts firing too aggressively → `app/core/security/lockout.py`
- WebAuthn → check origin / RP ID match between frontend and config

## Backups

Use `talky-db-backup.service`, triggered by the existing
`talky-db-backup.timer`, for scheduled and manual Postgres backups. The service
runs [db-backup.sh](../backend/deploy/db-backup.sh) and its adjacent
[backup_snapshot.py](../backend/deploy/backup_snapshot.py); production defaults
are container `talky-postgres-1`, database `talkyai`, and role `talkyai`.
Inspect the installed unit before a manual run: a reviewed backup-only
maintenance release may pin `ExecStart` to an immutable worktree while retaining
`WorkingDirectory=/opt/talky/backend`. Do not substitute a bare `pg_dump` command.

The root-owned configuration `/etc/talky/db-backup.env` must have mode `0600` and
contain an explicitly selected **existing**, active, verified platform-admin
UUID:

```ini
TALKY_BACKUP_PRINCIPAL_ID=<existing-platform-admin-UUID>
```

Before a dump is published the script counts the rows of `public.calls` inside
it. A dump that provably holds fewer rows than `TALKY_BACKUP_MIN_CALL_ROWS`
(default 1) is refused with `DB-BACKUP CRITICAL` and not published. If the
count cannot be read, the script prints `DB-BACKUP WARNING` and publishes the
dump; the final line then says `call_rows=unknown` instead of a number. A
server with no calls yet needs `TALKY_BACKUP_MIN_CALL_ROWS=0` in this file.

Use `sudoedit` to configure that file, then verify its ownership and permissions.
It is backup process context, not an account-creation step or a database role
promotion. Do not place a password, token or MFA secret in it. The service's
optional `EnvironmentFile` allows installation before configuration; the backup
itself fails when the principal is missing or invalid.

The helper opens a read-only repeatable-read transaction, sets the tenant bypass
and explicit principal GUCs, validates that principal, and exports the snapshot
used by `pg_dump --enable-row-security`. The keeper holds that same snapshot
until the dump finishes. This includes saved acknowledgement receipts (and
supplier evidence when that schema is installed) whose policies require an
active verified administrator in addition to tenant bypass. A concurrent role
change or deactivation cannot silently filter those rows from the validated
snapshot. Policies and role grants remain unchanged. Invalid principal, dump
failure or keeper failure prevents publication and retention; partial files are
removed. Container and host deadlines bound the operation.

For an on-demand run, first confirm the one-shot service is inactive; use the
service so its reviewed executable and private configuration are applied:

```bash
sudo systemctl show talky-db-backup.service -p FragmentPath -p ExecStart -p ActiveState
sudo systemctl start talky-db-backup.service
sudo systemctl show talky-db-backup.service -p Result -p ExecMainStatus
sudo journalctl -u talky-db-backup.service -n 30 --no-pager
systemctl list-timers talky-db-backup.timer --no-pager
```

Success publishes `/var/backups/talky/talky-<UTC stamp>.dump` and `.dump.sha256`
(default directory), checks the checksum and archive table-data entries, and
retains 30 days by default. A dump below half the previous size is deliberately
published but exits nonzero with a critical shrink alert; investigate it rather
than treating that exit as proof no archive exists. Table-data entry counts do
not prove every row is present. Keep dump contents and logs private.

### Restore test

Test restores monthly and before a release that changes recovery assumptions.
The tested production method uses a **new, isolated PostgreSQL cluster from the
exact production image ID**, not another database in the production container.
In the recorded production drill, the live cluster had no superuser role;
trusted extension restoration failed because its bootstrap role was demoted.
Do not promote the production
application role, use single-user mode, or change production privileges to make
a drill pass.

Use the reviewed, source-bound recovery procedure recorded in the
[remaining remediation session](sessions/2026-10-27-admin-remaining-remediation.md).
Its required boundaries are:

1. Bind the private archive to its exact path, size and SHA-256. Capture source
   schema heads, role flags, memberships, locale, extension versions/member
   ownership and ACLs, and selected counts in a read-only transaction. Record
   that this later observation is separate from the dump snapshot.
2. Create one uniquely owned container and volume with the same image, no
   network or published ports, bounded resources, and a Unix socket under a
   root-only `0700` directory. Mount only its new data volume, private socket,
   temporary initialization secret and read-only archive; never the production
   data volume. Bind evidence to the actual created container identity.
3. Recreate source non-system role metadata without copying passwords. Initialize
   the isolated bootstrap role as `talkyai` to preserve extension ownership;
   create an isolated maintenance role before demotion. Restore the **full**
   custom archive with ownership and ACLs retained, `--exit-on-error` and a
   transaction. Do not filter archive entries or pass restore-time `--no-owner`
   or `--no-acl` to hide differences.
4. Demote the isolated application role to the captured source flags before
   application checks. Compare restored metadata and selected data to the
   captured baseline. Keep populated receipt/decision roundtrips separate from
   empty-table observations; representative counts are not full-content proof.
5. For candidate migration validation, use an immutable matching checkout and
   explicit clone-only `DATABASE_URL`, `READ_DATABASE_URL` and
   `MIGRATION_DATABASE_URL` bound to that same owned database. Prove the
   actual Unix-socket database, role and NOSUPERUSER/NOBYPASSRLS state with each
   client before any migration; do not load a production `.env`. Upgrade and
   repeat only in that clone, then run the candidate runtime privilege and
   [restore compatibility](../backend/scripts/verify_restore_compatibility.py)
   checks. The compatibility checker does not migrate. Preserve selected full
   tenant/billing/receipt hashes across migration and record their row counts.
6. Preserve reports on failure. Close owned connections and remove only the
   recorded container and its exact owned volume after identity checks, plus
   the exact private temporary secret. Record cleanup and unchanged production
   service identities; never use a production-cluster `dropdb --force` shortcut.

Record archive size/checksum, start/end times, image and source/candidate schema
heads, scope of data comparisons, application checks, failures and exact cleanup.
Ship backups and evidence off-host with encryption; local restore success does
not establish that off-host recovery is configured. A daily logical dump gives
at best roughly a 24-hour Postgres RPO. Explicit RPO/RTO targets and measured
recovery times remain release-owner requirements; add WAL-based recovery if
that RPO is insufficient.

Redis AOF at `everysec` gives roughly a 1 s RPO. For a snapshot:

```bash
# REDISCLI_AUTH is inherited into the container by name; its value is never a
# redis-cli/docker argv item or shell-history token.
(
  set -Eeuo pipefail
  read -rsp 'Redis password: ' REDISCLI_AUTH && printf '\n'
  export REDISCLI_AUTH
  docker compose -f /opt/talky/docker-compose.yml exec -T \
    -e REDISCLI_AUTH redis redis-cli BGSAVE
)
```

For tighter RPO than 24 h, enable WAL archiving (`wal-g` / `pgBackRest`) or move
to managed Postgres.

### Recovery coverage and encryption keys

The database archive alone is not a host-loss recovery package. Before paid
launch, the recovery owner must record an approved off-host destination,
encryption/retention policy, remote checksum and freshness evidence, and a
tested way to retrieve the package without access to the original server.
The current `db-backup.sh` publishes local database dumps only. The separate
[database recovery tools](../scripts/database/README.md) also leave off-host
transport to the approved operating process; neither proves that production
has encrypted remote copies or point-in-time recovery.

Keep a protected copy of the complete required configuration off-host, with
these three independent keys recoverable through the approved secret store:

| Key | Data that depends on it |
|---|---|
| `SECRETS_MASTER_KEY` | Envelope-encrypted tenant secrets |
| `CONNECTOR_ENCRYPTION_KEY` | Connector tokens and other credentials using the connector encryption service |
| `TOTP_ENCRYPTION_KEY` | Two-factor authentication secrets |

Record custody references and authorized recovery operators, never key values,
in evidence. A new random key cannot decrypt an old backup. Preserve required
historical keys during a reviewed rotation; do not rotate keys to make a
failed restore appear healthy. This includes `CONNECTOR_ENCRYPTION_KEYS_OLD`
when restored ciphertext still depends on those versions. Restoring `.env` from the same lost disk is not
off-host key recovery.

During an isolated restore, verify a known test record from each encryption
class using the recovered keys, without printing plaintext or contacting any
provider. The audited wrong-key repair in `SecretsManager.get()` covers that
component only: no production code calls that method. Live provider, trunk,
connector and webhook secret reads use the encryption service and need their
own restore/decryption verification. The existing credential resolver can fall
back to the platform provider key when tenant-key decryption fails; this older
behavior is not repaired by the secret audit change.

Verify that a wrong key refuses access; tenant-secret reads must
also record a failed audit entry without increasing successful access counts.
Missing keys, failed decryption or failed audit persistence block acceptance.
Repeat the key-recovery drill at least quarterly and after key/custody changes.

Recordings and other objects require their own versioned or encrypted backup,
checksum inventory and restore rehearsal. Compare the restored database's
object references with the recovered files. Apply deletion and retention
reconciliation before reopening access; never resurrect an erased customer's
data or replay stale payment/call/queue effects automatically.

Agree RPO and RTO separately for the database, objects, keys/configuration and
queue reconciliation, then measure a complete host-loss drill against those
targets. No target or achieved objective is asserted by this runbook. A new
WAL/HA architecture needs an explicit operating decision under the production
readiness plan. Single-tenant recovery is also not implemented by the current
whole-database restore tools: keep its isolated dry-run, foreign-key ordering,
tenant/RLS verification and deletion-reconciliation acceptance open.

## Data retention

`talky-cleanup.timer` runs `app.workers.cleanup_worker` nightly at 03:00,
trimming `call_events` / `stream_events` / `call_legs`.

**It is in dry-run by default** (`CLEANUP_DRY_RUN=true`). Only flip it to
`false` once the retention windows are signed off.

The same nightly job also cleans up the documents of Buy Now requests, and that
part has its own switch, `NUMBER_REQUEST_RETENTION_DRY_RUN`:

- Not set: it follows `CLEANUP_DRY_RUN`.
- Set to `0`, `false` or `no`: the Buy Now documents are really deleted, **even
  while `CLEANUP_DRY_RUN=true`**.
- Set to anything else (including `off` and an empty value): a dry run, even
  while `CLEANUP_DRY_RUN=false`.

So `CLEANUP_DRY_RUN=true` alone does not stop the Buy Now deletion: also remove
`NUMBER_REQUEST_RETENTION_DRY_RUN` or set it to `true`. The job's final log line
`number_request_retention ... dry_run=... dry_run_source=...` names the switch
that decided. (Recordings have their own switch as well,
`RECORDING_RETENTION_PURGE_ENABLED`.)

```bash
systemctl list-timers 'talky-*' --no-pager
journalctl -u talky-cleanup --since yesterday
```

## Privacy notice email job

`backend/scripts/send_privacy_notice_email.py` emails the Privacy Policy notice to
eligible users, once per person and policy version, and records every delivery
attempt in the table `privacy_notice_emails`. **A dry run is the default and
changes nothing**: it only prints counts. Nothing is sent without `--send`, the
subject file and the body file, and the two files hold the text the product owner
approved. The release 49 report on 1 December 2026 recorded a production
dry run: 28 profiles read, 19 would send, 5 inactive, 3 platform staff and
1 without active membership. Nothing was sent or written. The one-person
delivery and full mailing are still pending.

The product owner's 1 December decision is to email every active,
email-verified person with an active home-account membership, including
partner account users. Keep the job's default audience and deduplication.
Platform staff are excluded. Keep the effective date of **23 December 2026**.
Start the mailing as soon as the product owner approves the wording, before
that date. Only the operator may explicitly retry failed or uncertain attempts.

**Wording approved by the product owner.** On 7 December 2026 the product owner
approved the subject and the plain-text body exactly as drafted. The two files
[subject.txt](privacy-notice/2026-12-23-draft/subject.txt) and
[body.txt](privacy-notice/2026-12-23-draft/body.txt) are the approved wording.
Pass them unchanged as `--subject-file` and `--body-file` for both the test and
full sends. The one-person delivery and the full mailing are still to be done;
nothing has been sent.

The code is in `/opt/talky/backend`, the interpreter is
`/opt/talky/backend/venv/bin/python`, and the settings are in
`/opt/talky/backend/.env`. The application reads that file by itself
(`app/core/config.py`), but the Redis settings come only from the process
environment. Recommended form, which loads the whole file as the services do (it
runs as root, as the services on the production server do):

```bash
sudo systemd-run --wait --pipe --collect \
  -p WorkingDirectory=/opt/talky/backend -p EnvironmentFile=/opt/talky/backend/.env \
  /opt/talky/backend/venv/bin/python scripts/send_privacy_notice_email.py --policy-version 2026-12-23
```

Fallback, from `/opt/talky/backend`, with the interpreter alone (as root, because
the settings file may be readable by root only):
`sudo venv/bin/python scripts/send_privacy_notice_email.py --policy-version 2026-12-23`.
The difference: without the Redis settings every send prints that the delivery
outcome was not recorded. Mail still goes out and the ledger is still written.
Everything below uses the recommended form's command line after the interpreter.

1. Before delivery, the operations owner checks `EMAIL_USER` and `EMAIL_PASS`
   are configured, the effective `BRAND_NAME` is Talk-Lee, and the
   provider permits the defaults of 10 messages per batch, a 60-second pause
   and 100 per run. Check `NUMBER_REQUEST_DECISION_EMAIL` separately for
   Buy Now (unset or enabled).
   Record the checks without credential values. Repeat the production dry run
   for current counts (the date is the policy version, `YYYY-MM-DD`):
   `scripts/send_privacy_notice_email.py --policy-version 2026-12-23`
2. One-person test send (the user id is that person's; give the two files by
   their full paths):
   `scripts/send_privacy_notice_email.py --policy-version 2026-12-23 --send --only-user <id> --subject-file <subject.txt> --body-file <body.txt> --max-per-run 1`
3. The operations owner verifies the approved date, policy link and contact in
   the delivered test message. Then run the full send in batches of up to
   100 people per invocation (repeat until "remainder" is 0):
   `scripts/send_privacy_notice_email.py --policy-version 2026-12-23 --send --subject-file <subject.txt> --body-file <body.txt>`

Accounts that are suspended or pending deletion still receive the notice when
the person and their membership are active and their email is verified. The
count "of these, in an account that is not active" shows how many.

Record the UTC time, policy version, role conducting the run, exit code and
aggregate sent, failed, skipped and remainder counts for each invocation in
this runbook or a session note. Also record the test message inspection and
the final outstanding/previously failed count. Report per-run figures
separately because the skipped count includes people sent to in earlier runs.
Keep addresses and account identifiers out of the record.

Read the counts before a full send:

- "profiles read" is not 0 (0 usually means row security hides the rows).
- "no active membership" is not nearly everyone.
- "already sent" and "previously failed" are 0 before the first mailing.
- The test person will not get the final text again for that version, so test
  with the final subject and text.
- A line of the text over 900 bytes is refused: break long paragraphs into lines.

Exit codes: 0 finished; 2 refused or stopped before or without finishing (bad
arguments or files, mail settings not complete, another send running, selected
user not found or not eligible, no profile could be read, database error); 3 at
least one delivery was not confirmed (this includes a stop at the limit of
failures in a row), or a person or a duplicate's record was left out because a
row lock timed out.
A person left out by a lock timeout has no ledger row and is picked up by the
next run. `--retry-failed` mails people whose earlier attempt was not confirmed;
that attempt may have reached the mailbox, so some people can get a second copy.

Database rights the job needs: `privacy_notice_emails` SELECT, INSERT, UPDATE;
`user_profiles`, `tenants`, `tenant_users` and `roles` SELECT and UPDATE (UPDATE
only because the claim takes a shared row lock, `FOR SHARE`).

### Dashboard dismissal history

`GET /api/v1/auth/me` returns `privacy_notice_dismissals_available: true` with
the person's version list, including an empty list when nothing was dismissed.
If only the dismissal read fails, the profile still loads, the flag is
`false`, and the list is empty for compatibility. During the notice period the
updated dashboard waits for a successful profile read, including a page
reload, before showing the banner. It keeps earlier confirmed dismissals.
These fields govern display only. Policy acceptance and email delivery have
their own records.

The web and API changes can roll out or roll back independently without a
schema migration. Older dashboards ignore the flag. An older API omits it,
so the dashboard uses the previous version-list and local dismissal behavior.

## Support jobs

`talky-support-jobs.timer` runs `app.workers.support_jobs` every 15 minutes.
Each run marks newly missed support deadlines (once per ticket per deadline)
and alerts staff by Slack and `SUPPORT_STAFF_ALERT_EMAIL`. The run in the first
quarter of each hour also closes tickets resolved more than 7 days ago,
deletes uploads never attached within 24 hours, marks bot conversations idle
for 24 hours as abandoned, and deletes bot transcripts older than
`SUPPORT_TRANSCRIPT_RETENTION_DAYS` that never became a ticket. It exits 0
without touching anything while `SUPPORT_ENABLED=false`.

```bash
systemctl list-timers talky-support-jobs.timer --no-pager
journalctl -u talky-support-jobs --since '1 hour ago'
sudo systemctl start talky-support-jobs.service                 # run the deadline pass now
sudo systemd-run --wait --pipe -p WorkingDirectory=/opt/talky/backend \
  -p EnvironmentFile=/opt/talky/backend/.env \
  /opt/talky/backend/venv/bin/python -m app.workers.support_jobs --hourly   # force housekeeping now
```

Help articles come from the in-app docs. After a docs change is deployed, run
the import with the backend environment (idempotent; `--dry-run` parses without
touching the database). Staff articles are edited in the staff console and are
never overwritten by the import.

```bash
sudo systemd-run --wait --pipe -p WorkingDirectory=/opt/talky/backend \
  -p EnvironmentFile=/opt/talky/backend/.env \
  /opt/talky/backend/venv/bin/python scripts/import_support_articles.py
```

## Rotations

| Secret | Cadence | Procedure |
|---|---|---|
| `JWT_SECRET` | 90 days | Coordinate a window; **all sessions invalidate**. Plan support coverage. |
| `KMS_MASTER_KEY` | 365 days, or on suspected compromise | Re-encrypt sensitive columns (`app/core/kms.py`). **Do not rotate without a tested re-encryption job.** |
| AI provider keys | per provider | Edit `/opt/talky/backend/.env`, then `sudo systemctl restart talky-api talky-voice-worker` |
| DB / Redis passwords | 180 days | Edit the compose env, recreate the containers, restart all units, verify **before** revoking the old credential |
| TLS certs | monitor expiry | Alert at 14 days out or more |

Every unit reads `EnvironmentFile=/opt/talky/backend/.env`, so any `.env` change
requires a restart of the units that consume it — systemd does **not** reload it
on its own.

## Escalation

1. **Sev 1** (full outage): page on-call, then engineering lead, then CTO
2. **Sev 2** (degraded): on-call investigates, opens an incident channel
3. **Sev 3** (single feature): ticket, fix in the next deploy window

Document every Sev 1 in a post-mortem within 5 business days — blameless,
focused on systemic causes, with action items tracked to completion.

---

## Local development

For a laptop stack (full docker compose, including a `backend` container that
does **not** exist in production) see
[DEPLOYMENT.md → Local development](./DEPLOYMENT.md#local-development-docker-compose).
