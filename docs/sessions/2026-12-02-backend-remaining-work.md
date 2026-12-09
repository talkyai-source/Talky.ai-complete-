# Backend remaining work · 2 December 2026

The product owner requested the 1 December backend handoff. The implementation starts at `7dc3aeb8`. The [scope exception](../production-readiness/execution-tracker.json) covers the requested remediation. The website DOCX release has a separate branch and release sequence.

## Agreements between the backend and frontend

- **N2 — privacy notice.** The agreed addition to `GET /api/v1/auth/me` is `privacy_notice_dismissals_available`. A failed optional lookup returns false. The dashboard waits for a successful profile read before showing a possibly dismissed notice. A successful read returns true alongside the dismissal list. The existing array and the older-server fallback are preserved.
- **N4 — call review.** The agreed addition is `PATCH /api/v1/calls/{call_id}/review` with a single `rating` from 1 to 5. The server updates the rating atomically and returns the full review. Editing or deliberately clearing tags or a comment still uses the existing full-review PUT. Release the backend before switching website writers to PATCH.
- **N1 — access messages.** The proposed permission message is “You don’t have access to do this. Ask your account administrator for help.” The proposed role message is “Your account role doesn’t allow this action. Ask your account administrator for help.” These cover the two RBAC refusals and the matching support permission checks. The role and permission checks still return HTTP 403. The product owner's request to change the wording is recorded. The product owner approved these sentences on 7 December 2026, and they were built on 10 December 2026 with a plain apostrophe (`don't`, `doesn't`), as the approved list writes them.
- **BN5 and N3.** The product owner's approvals for the eleven submission messages and both decision emails are recorded in the [Buy Now session](2026-11-25-buy-now-backend.md). An unknown waiting count already permits Submit. The backend enforces the cap when saving.
- **PA1.** The [retention and access-request guide](../../backend/docs/dsar_retention.md) covers both privacy notice tables, the foreign-key cascades on actual deletion, and what is retained on deactivation or membership removal.

## Production observations on 2 December

The deployed backend checkout was `5085909379cff7cc3b442e0063edd6cde228dce1`. Public liveness and readiness both returned HTTP 200. The checks below were read-only.

| Check | Evidence and remaining work |
| --- | --- |
| L1 · Migration and tables | The release 48 operations record verified `0110_privacy_notice`, both privacy tables, their foreign keys and application access. Release 49 reported the same revision and completed the count-only notice run. A fresh check of the revision, the Buy Now tables, both notice tables and permitted staff-role values belongs to the database operator. |
| L2 · Document storage | The configured path uses the default `/opt/talky/backend/number_request_documents`. The directory is mode `0700` on ext4, owned by `root`. Both live API processes run as `root`. The requested `talky` ownership still needs an operator-coordinated service and directory transition. Changing ownership alone could break a subsequent release. |
| L2 · Backup | The production database backup timer was active and its service reported `failed` with an exit-code result. The latest service invocation logged a verified local database dump and a failed FTP publish. These checks did not establish why the FTP transfer failed. A successful off-host backup and a restore into an isolated directory using the matching database dump remain acceptance requirements. |
| L3 · Encryption | The production settings select production mode and the default local key provider. The configured master key passed the expected 64-hex-character shape check. No key value was recorded. A working independent escrow or restore of the key remains for the operations owner to demonstrate. |
| L4 · Mail and branding | The production mail username and password were configured, Buy Now decision emails were enabled, and the effective brand was Talk-Lee. The mail provider's allowance for 10 messages per minute and 100 per run still needs confirmation. |
| L5/L6 · Admin routing | The deployed Admin bundle uses `https://admin.talkleeai.com/api/v1`, the same origin as the console. Requests to the normal staff queue and auth routes through that origin returned JSON HTTP 401 while signed out, as did the direct API. A direct cross-origin request did not return the Admin allow-origin header and its preflight returned 400. The current same-origin routing does not require G2's proposed exposed-header change. The hosting project's raw environment setting was inferred from the compiled value. |
| BN1 · Upload size | The enabled nginx API configuration file contains `client_max_body_size 50m`, above the current 21,233,664-byte route requirement. The operator login could not run the full effective `nginx -T` dump. The upstream limit and an end-to-end near-limit submission still need to be checked. Keep the current 10 MiB per-file default. |
| BN7 · Workers | Both live API services have an explicit `--workers 1`. They are separate processes. A process-local allowance cannot enforce a single per-user limit across both. |

The operations owner can record L1 and G10 together using the authorized read-only database session. These queries return versions, presence flags and a count.

```sql
BEGIN READ ONLY;
SELECT version_num FROM alembic_version;
SELECT to_regclass('public.telephony_number_requests') IS NOT NULL AS requests_present,
       to_regclass('public.telephony_number_request_documents') IS NOT NULL AS documents_present,
       to_regclass('public.privacy_notice_dismissals') IS NOT NULL AS dismissals_present,
       to_regclass('public.privacy_notice_emails') IS NOT NULL AS email_ledger_present;
SELECT convalidated, pg_get_constraintdef(oid)
FROM pg_constraint
WHERE conrelid = 'public.user_profiles'::regclass AND conname = 'chk_user_profiles_role_valid';
SELECT count(*) AS legacy_staff_profiles FROM public.user_profiles WHERE role = 'super_admin';
COMMIT;
```

Use an operator session authorized to see the aggregate across accounts. A row-security-filtered count alone cannot establish the absence of legacy profiles.

## Implementation boundaries from the handoff

| Item | Disposition |
| --- | --- |
| G10 · Staff role | Migration 0035 and the current schema require the canonical platform role. The authenticated route rechecks the session principal. Verify the production constraint is validated and the count of stored legacy `super_admin` profiles is zero before closing the finding. The operator should review any unexpected rows individually. An ordinary tenant role never establishes global staff authority. |
| G2, G7 and G11 | The production console uses a same-origin API. Both the clean-scan requirement and the maximum file-size override were unset in the production settings. The defaults leave clean scans optional and cap files at 10 MiB. Scanning and a higher upload limit require separate operational work. |
| G6 · Staff queue performance | The queue uses an explicit tenant predicate while reading each account. The repository’s tenant SQL inventory flags a directory join without a bound tenant as unscoped, and the staff queue test requires an explicit tenant argument for each request query. The existing staff transaction enables the application’s global row-security setting. A different, reviewed database read policy is needed for a single global SELECT. This performance change remains open. |
| BN8 · Replays | The existing guard counts authenticated attempts before reading upload contents. The earlier Buy Now review deliberately retained that limit. Separating exact replays from new submissions while still bounding repeated document reads remains open. |
| G3, G4, G8 and G9 | All-status and cursor pagination, requester/reviewer display names, decision idempotency keys and staff undo/resend are optional. The existing decision route atomically rejects duplicate decisions. The product owner has not selected these additions. |

## Release and recovery

Release the reviewed backend before publishing the two web consumers. Run the route-contract and tenant-SQL checks on the actual merged revision. Confirm the new API returns the dismissal availability flag and that an authorized QA user can change a rating without replacing existing comments or tags. Then publish the dashboard through the existing website release process.

On the backup host, the database backup service must see the same document directory as the API. A custom `NUMBER_REQUEST_DOCUMENTS_DIR` must also be set in the backup service's environment. Each new dump containing the document table has a companion archive named `<dump>.documents.tar`. The archive contains only encrypted files referenced by that exact dump. The database checksum also identifies when a document companion is required. An incomplete FTP retry keeps earlier recovery points and reports the missing documents. A mounted snapshot records its document coverage separately from its database copy. The dump holds the wrapped document keys, and decryption also requires the original key provider.

Run recovery commands from the repository root. Restore into a fresh private directory with the matching dump.

- For a local copy, run `python3 scripts/database/number_request_backup.py restore --archive <archive> --dump <matching-dump> --destination <new-private-directory>`.
- For a mounted off-host copy, first run `python3 scripts/database/offhost.py restore-payload --bundle <snapshot-directory> --destination <new-unpacked-directory> --passphrase-file <private-recovery-passphrase-file>`. Use the local restore command above with the unpacked `number-request-documents.tar` and `database.dump`.
- For an off-site FTP copy, run `python3 scripts/database/offsite_ftp.py restore-documents --dump <matching-original-dump> --destination <new-private-directory>`. Keep the dump's original `talky-YYYYMMDDTHHMMSSZ.dump` filename, which identifies the remote copy.

Rehearse in an isolated recovery environment. Verify permissions and decryption using authorized test evidence before marking off-site recovery complete.

The application now claims the ten-per-hour upload allowance in Redis wherever the environment requires shared Redis. Both production API processes therefore use the same per-user budget. If the shared limiter is unavailable, it refuses a new upload before reading the files. Exact replay accounting is tracked as BN8 above.

## Mail and designated-account acceptance

The [notice runbook](../RUNBOOK.md) records the 1 December audience and timing decisions and links to the exact draft wording. Release 49's preview read 28 profiles and found 19 eligible. The production test message and full send need the product owner's approval on the wording, the designated QA inbox and the operator's current counts. Record the one-person receipt before the full mailing and keep counts for each run. The deadline in the brief is **before 23 December 2026**.

The customer and staff QA sessions are also needed for two near-limit Buy Now submissions, four document downloads, one approval, one rejection with a reason, both inbox receipts, and the corresponding audit events. Record the two limit messages using designated test data. Keep identities and document contents out of the evidence. A signed-out 401 establishes routing only.

The product owner retains the decisions on document retention, turning on destructive cleanup, a scanning service, the three-request cap and submission roles, customer-visible status, and how number selection, pricing, payment and activation work after approval.

## Local verification

On the integrated branch the ten modules named in the handoff and the new archive and rating regressions ran together. **All 359 passed, with zero skipped**, including the repeat on the final backup code. They ran with PostgreSQL 16 on loopback. The named run exercised staff routes, the restricted database role, both notice tables, the mailing job with synthetic recipients, the document backup/restore path and concurrent rating saves. The dashboard and API changes passed TypeScript and the generated OpenAPI consistency check. The proposed branch also merged cleanly with the separate website DOCX candidate in a Git merge-tree check. No production release follows from these checks.


The wider backend unit run covered 1,305 modules present at the start. It recorded **25,960 passes, two failures and 110 skips**. Both initial failures passed when their parameterized test functions were repeated separately (nine passes). The added document-backup module also ran in the named and backup suites. The backup retry and restore review passed 69 targeted checks, including real GPG and GNU checksum verification. These groups overlap.

The dashboard privacy and review changes passed 36 and 24 focused frontend tests respectively. On the integrated checkout, TypeScript, the generated OpenAPI consistency check, the backend Ruff gate and the backup script syntax check passed. The local Edge browser attempt timed out during development server startup. It produced no browser result.

Across the complete integration inventory, independent collection confirmed **1,633 distinct cases**. After combining the first pass with reruns on the required disposable PostgreSQL and Redis fixtures, **1,580 passed, 33 failed, 19 had setup errors and one skipped**. Four standalone microphone scripts contain no pytest cases and were excluded from these totals. The new call-review PostgreSQL module, both privacy tables, the staff queue and the document restore paths were exercised. The integration suite remains open.

| Outstanding integration result | Reason identified |
| --- | --- |
| 13 failures | Historical migration tests expect head 0081. The current schema head is 0110. |
| 12 failures and one skip | Voice and speech-provider diagnostics need a live server or provider setup. |
| 8 failures | Older connector, meetings and streaming-latency tests have incompatible request, startup, router-inspection or timing assumptions. |
| 19 setup errors | Ten acknowledgement fixtures seed a disallowed campaign status, eight older row-security fixtures have conflicting disposable-database name requirements, and one interactive helper expects undeclared voice fixtures. |

These findings were present in the baseline paths inspected. No regression in the requested changes was identified. The named suites and the focused backup checks overlap the broader results and should be reported separately. The local fixture servers were stopped.

## Integration with main on 4 December 2026

The release candidate includes the December 2 handoff on top of `d0939170`, which contains the later help-centre and PayPal changes. The quick rating control keeps the current read-error, retry, session and alignment behavior. It submits only the rating to the API. The merged SQL keeps the tenant predicate on a conflicting review and updates its comment and tags atomically when a full edit is requested.

All 359 named backend checks passed against the disposable PostgreSQL 16 fixture. A separate run passed 226 access, support, FTP backup and route checks. All 31 mounted backup checks passed. The tenant SQL inventory checked 1,419 statements with zero errors. The backend Ruff gate and backup shell syntax check passed. The five focused dashboard test modules passed all 68 checks. TypeScript and the OpenAPI consistency check passed.

Deploy and verify the backend PATCH route before releasing the dashboard. The privacy email still needs the product owner’s approval of the exact wording and a designated test account. Production acceptance and off-site recovery still require the evidence listed above.

## Production checks on 4 December, Pakistan time

The deployed backend was `d1a4ab86616bde49cc2e3ba4e6b4c7f92cec812d`. Public liveness and readiness both returned HTTP 200. These observations precede the candidate deployment.

| Check | Observation |
| --- | --- |
| L1 and G10 | A read-only transaction returned `0110_privacy_notice` and confirmed both Buy Now and both privacy-notice tables. The staff-role constraint is validated, admits `platform_admin` and excludes `super_admin`. Row security was active for the application connection, so no cross-account count was reported. |
| L2 and BN7 | The default document directory exists on ext4, mode `0700`, owned by `root`. Both running API services use `root` and configure one worker each. The requested service-account and directory ownership transition remains open. |
| L3, L4 and Brand | The backend selects production mode with local encryption. The master key has the expected hexadecimal length, both mail credentials are configured, the decision-mail switch is enabled and the effective brand is Talk-Lee. Key escrow and the provider’s actual sending limits still need independent confirmation. |
| L5 and L6 | The served Admin bundle uses `https://admin.talkleeai.com/api/v1`. The staff endpoint at that origin returned JSON HTTP 401 to a signed-out request. The direct API does not allow the Admin origin through CORS. The deployed console uses its same-origin route. |
| BN1 and G7 | The enabled API nginx configuration contains `client_max_body_size 50m`. Production has the default 10 MiB per-file setting and optional clean scans. A real two-file upload across the entire public route still needs a designated test account. |
| Off-site backup | The timer is active. On 3 December at 02:34 UTC, the service verified its local dump and then exited 1 on the FTP upload. Three recent failures report curl exit 67, a denied login. The backup directory is private and an operator still needs to verify the latest off-site recovery point. [curl error codes](https://curl.se/libcurl/c/libcurl-errors.html) |

The prepared GO LIVE wrapper leaves the optional replacement FTP password empty. The release and database role scripts check their local pre-change backups. Restoring off-site coverage requires a working storage login, a successful upload and a verified restore of the matching dump and document archive. The encrypted document backup code in this candidate uses the configured storage login.

All 16 recording-bar checks also passed after the mock was updated for the rating-only PATCH and the full comment PUT. The full set of focused dashboard checks for this integration now totals 84.
