# Two-server operations

Use this guide on a new, isolated layout. The existing single-host services and installer remain separate. Review each rendered configuration on its destination. The sample inventory uses documentation addresses and contains no credentials.

| Stage | Required evidence before continuing |
|---|---|
| [Two-host lab](lab-phase1.md) | A spare line works in both directions, media reaches a remote gateway, ARI follows a moved address and the interim host has a private route |
| [Move the data](move-1-database.md) | Verified backup, rehearsal duration, unchanged schema heads and row counts, working TLS and a point-in-time restore |
| [Application rollout](deploy-by-role.md) | One healthy owner, a reachable standby, matching shared settings and reversible code before any migration |
| [Move calls and DNS](move-2-phones-and-dns.md) | All six drills have passed, certificates work independently, operator and carrier are ready |

## Provision one role at a time

Start in the repository root on the intended host. Use the backend virtual environment for Python commands. Allocate a new private directory for each run. Keep reports, private inventory, operator settings, access files and real addresses outside this repository. Capture UTC start, finish, node, Git revision, observed downtime, data loss and the decision to continue or abort. Do not record phone numbers, access values or customer content in evidence.

Follow [the renderer](../../infra/ha/README.md), [database pair](../../infra/ha/data/README.md), [application front](../../infra/ha/app/README.md), [firewalls](../../infra/ha/phone/firewall/README.md), [edge](../../infra/ha/phone/edge/README.md), [moving addresses](../../infra/ha/phone/keepalived/README.md) and [certificates](certificates.md). These guides describe different services. Installing the application units does not install the operating system packages, database services, nginx sites or phone stack.

Prepare `/etc/talky/role.env` from [the commented reference](../../backend/deploy/roles/role.env.example). Assign a unique node name, the matching private IP, the role and an explicit singleton value. Choose `network` dependencies on APP. Assign the singleton to exactly one APP. Place the checked-out code at `/opt/talky`, create the service users, writable media directories and gateway executable, and populate the backend environment separately.

```bash
bash backend/systemd/roles/install-role-services.sh --plan --role-file "$ROLE_FILE"
bash backend/systemd/roles/install-role-services.sh --role-file "$ROLE_FILE" --inventory "$INVENTORY" --stage "$NEW_STAGE"
```

Check every unit, directory and drop-in in the stage. Confirm the node identity matches the private inventory. Verify the dependency probes and operator alert configuration. On the **new host only**, after review, the following command installs and enables the units for the next boot. Start them under supervision once their dependencies are ready. Never use the single-host installer on these machines.

```bash
bash backend/systemd/roles/install-role-services.sh --inventory "$INVENTORY" --apply
bash backend/deploy/roles/verify-role-timers.sh
```

## Monitoring contract

- APP nodes have `TALKY_APP_NODES=app1,app2`, `TALKY_DIALER_NODES=app1,app2`, `TALKY_REMINDER_NODES=app1,app2` and `TALKY_VOICE_NODES` naming only the singleton. Set `TALKY_WATCH_NODES` to the comma-separated list of all monitored hosts. Set certificate paths on each APP. The local listener on port 8030 reports traffic eligibility. Dependency status is checked separately.
- The singleton reads two private Patroni endpoints in `TALKY_PATRONI_URLS`, the two moving edge addresses in `TALKY_EDGE_VIPS` and the active Asterisk IP in `TALKY_SIP_VIPS`. Each APP checks its own listener. The singleton requires both reports to be fresh. A standby remains eligible for dashboard traffic.
- On each edge, `TALKY_HA_VIPS` lists the public and private moving addresses. On each SIP host it lists the moving Asterisk address. Set `TALKY_EDGE_WATCH_HOST` to the fixed private IP of the same-numbered edge on each SIP host. The restricted edge connection passes only the named health report. Its expiry is measured from creation. Edge hosts need no Redis access. SIP and APP reach the primary over the private HAProxy connection.
- Database hosts use `TALKY_RESTORE_RECEIPT` for the latest approved drill result. The backup health timer runs on the selected backup role. If `TALKY_BACKUP_RECEIPT` is set it must identify an accessible, current receipt on that host. Only set `TALKY_WAL_OFFHOST=yes` once the pinned encrypted remote destination is ready.
- The missing-owner alarm has a 120-second grace period. A reported split in address ownership, unknown owner, unverified leader or stale monitor requires investigation. Never fix an alarm by forcing the Redis lease. Keep real notifications and the synthetic carrier timer disabled during local testing.

## Failure drills

Run [APP](drill-app.md), [SIP](drill-sip.md), [edge](drill-sip-edge.md), [database](drill-db-primary.md), [Redis](drill-redis-failover.md) and [restore](drill-restore.md) separately. Restore redundancy and record the result before starting the next drill. An absent or skipped observation is an open check.
