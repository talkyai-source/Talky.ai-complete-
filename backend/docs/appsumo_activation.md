# AppSumo activation and reconciliation

The integration is off by default. It supports a single product with stand-alone lifetime licenses, a versioned monthly allowance and finite limits. Confirm the listing and terms with the marketplace before enabling it. Choose automatic activation or one-time codes for the agreed product. Subscription renewals and linked add-ons require separate approval and implementation. No commercial terms are seeded.

## The two switches

Both are off by default. The API reads them at startup, so restart it after a change.

| Setting | What it controls |
|---|---|
| `APPSUMO_ENABLED` | The connection to AppSumo: signed messages, refunds, tier changes, sign-out and the staff view. Keep it on while any license is in use. |
| `APPSUMO_INTAKE_ENABLED` | New activations only: the redemption link, the callback, code entry and the final confirmation. It has an effect only while `APPSUMO_ENABLED` is on. |

| `APPSUMO_ENABLED` | `APPSUMO_INTAKE_ENABLED` | Result |
|---|---|---|
| off | off or on | Nobody can activate. Refund messages are not received. Existing buyers still see their plan and minutes. |
| on | off | Nobody can activate. Refunds, tier changes, staff search and existing buyers work. |
| on | on | New activations are open. |

### Open new activations

1. Finish the release, runtime access and partner checks below on a test environment.
2. Set `APPSUMO_ENABLED=true`, leave `APPSUMO_INTAKE_ENABLED=false`, and restart the API. Confirm that a signed partner test message is accepted and that `/appsumo` says new activations are paused.
3. Set `APPSUMO_INTAKE_ENABLED=true` and restart the API. Confirm that `/appsumo` shows the steps and the published tiers, then complete one approved test activation.

### Stop new activations

1. Pause the listing in AppSumo first, so nobody buys a deal they cannot activate.
2. Set `APPSUMO_INTAKE_ENABLED=false` and restart the API. **Leave `APPSUMO_ENABLED=true`.** Turning it off also stops refund messages.
3. Confirm that `/appsumo` says new activations are paused. Confirm that one active buyer still sees the plan in Billing.

A paid but unused purchase stays valid. The page tells the buyer so. Reopen activations for these buyers or arrange a refund through AppSumo. Compare the partner snapshot below to find them: they are the active licenses that no workspace has claimed. An activation that was open in a browser when the switch changed is refused, and nothing is granted.

## Find a license for a buyer

Platform administrators open **Payments** in the admin panel, then **AppSumo licenses** and **Review workspace**. Enter the full license key or code under **Find by license key or code**. The search needs an exact match. It shows the tier, the state, a refund or a replacement after a tier change, and the linked workspace. **Open license record** shows the history, limits and minutes.

Every search and every opened license record is recorded in the audit log with the staff account, the time, whether something was found and the workspace. The key is not stored there, only a short digest of it. If the record cannot be written, the search fails and shows nothing. Never ask a buyer to put a key or code in a public ticket.

## When an AppSumo message fails

The health check raises the alert `appsumo_events` in four cases. The first three apply while `APPSUMO_ENABLED` is on:

- **A signed message was not applied.** It stays listed for seven days, or until the same message succeeds.
- **Three or more messages had a wrong signature within a day.** Either the signing key does not match, or somebody else is sending messages. One or two wrong signatures raise no alert, so compare the partner snapshot below after every key change.
- **The product number or the signing key is missing on the server.** The API then refuses every message. Set the value and restart the API. Then ask AppSumo to send the missed messages again.
- **`APPSUMO_ENABLED` is off while a license is in use.** Refund messages do not arrive then. Switch it on, restart the API and compare the partner snapshot below.

1. Look at the API log for the time of the alert. It names the reason without keys or buyer details.
2. For a failed message, repair the cause first. A plan name or tier that is not in the published offer is the usual one. Then ask AppSumo to send the message again and confirm the alert clears.
3. For wrong signatures, compare the signing key in the partner portal with the server setting. Do not switch the check off.
4. If a refund was missed, compare the partner snapshot below. Do not change a license by hand.

Before opening the offer, name one person who receives this alert and one replacement. Prove that the alert reaches them with a test message that fails on purpose.

## Prepare a release

1. Rehearse a restore and apply the current Alembic migrations on an isolated database. Check the migration owner, service privileges, forced row policies and the empty initial catalog. The service uses the repository's existing transaction-local tenant and service scopes.
2. Agree on the exact partner plan names, tier numbers, start times and the handling of top-ups, plan changes, cancellations and refunds. A running or scheduled campaign uses one deployed agent. Active and pending memberships count. Open invitations also count at activation and invitation time. A replacement link for the same recipient reuses the invitation. The database checks membership again when a recipient joins. Record the approved limits, currency and fees in the private offer sheet.
3. Prepare the catalog outside the checkout. Use UTF-8 JSON. The root has one positive integer `product_id` and a non-empty `versions` array. Each row must contain every field below. Duplicate fields, unexpected fields and repeated version names fail validation.

| Field | Meaning |
|---|---|
| `version` | Stable identifier of up to 32 lowercase letters, digits, hyphens or underscores. Start with a letter or digit. |
| `partner_plan_name`, `tier` | Exact marketplace plan name and positive integer tier. |
| `effective_from` | ISO 8601 timestamp including a UTC offset. The latest matching version effective at the purchase time applies. |
| `minutes`, `users`, `agents`, `campaigns`, `concurrent_calls` | Positive integer limits. No unlimited sentinel. |
| `allow_topups` | JSON boolean for optional purchases. Global payment controls also apply. |

Run the command from the backend directory. The validation step needs no database access. Review the exact private file and retain its digest with the approval record. A digest identifies the bytes and does not by itself constitute approval.

```sh
python -m scripts.appsumo_offer validate "$OFFER_FILE"
```

During the approved release, provide the reviewed target's `DATABASE_URL` and matching `APPSUMO_PRODUCT_ID` through the environment. Confirm the target and the digest independently. Publication installs immutable terms and private plan rows in one transaction. It neither starts a checkout nor assigns a license. Repeating an identical publication is safe. Issue a new version to change terms.

```sh
python -m scripts.appsumo_offer publish "$OFFER_FILE" --approve "$REVIEWED_SHA256"
```

### Check saved call limits before this release

This version refuses calls when a saved country, prefix, time zone or calling hour is not valid. Earlier versions ignored such an entry. Before the release, list the workspaces that need a correction. The command only reads. It uses the owner connection in `MIGRATION_DATABASE_URL`.

```sh
python scripts/check_call_limits.py
```

Exit 0 means every active limit can be applied. Exit 1 lists each workspace ID with the settings to correct, for example `1900` instead of `+1900` or `UK` instead of `GB`. Exit 2 means the check could not run. Correct the listed workspaces first, otherwise their campaigns wait.

## Verify runtime access

The database checks the tenant plan on new calls, campaign starts and membership changes as soon as migration 0111 is present. This also applies to ordinary accounts with marketplace activation switched off. In the restored test environment, run the existing-worker checks against each intended database role before rollout. A restricted dialer must be able to read the tenant ID and plan and take a row lock. The standard service contract already includes tenant reads and updates. The isolated dialer tests limit the row-lock permission to the timestamp column and verify that the role cannot change plans or balances. A missing permission must stop the dial before a provider receives it.

Run `tests/integration/test_dialer_destination_busy_pg.py` and `tests/integration/test_dialer_stuck_and_lost_leads_pg.py` on a disposable migrated database. For an enabled offer, also verify access to the active license, tier, seats, campaigns and calls with the actual worker role. Keep the launch closed if a role cannot perform these checks. Review permissions with the database owner before changing any real grants.

From the backend directory, compare the application role with the expanded contract after migration. The first command prints requirements offline. The second reads the configured database catalogs. It checks the application role and any configured read replica without creating roles or changing grants.

```sh
python scripts/verify_admin_runtime_privileges.py --contract --appsumo
python scripts/verify_admin_runtime_privileges.py --appsumo
```

Require a passing result with `appsumo_checked` true. The ordinary preflight also selects these checks when `APPSUMO_ENABLED` is on. Verify the application can use the billing ledger ID sequence and read supplier assignments. Catalog publication and statement import use separate operator privileges. Repeat the buyer and staff permission checks through the user interface.

Read the optional contract’s `restricted_operations` as denials. The service role must have no ownership, trigger creation or truncate rights on the ten new tables. Keep the original invoice table private to the import and reconciliation operators. Check table and individual column grants, including those inherited through other roles. If a release check flags an extra permission, have the database owner review the grants and defaults before testing again. The preflight makes no changes. Where one login both owns the tables and runs the app, grants cannot separate these rights. `--shared-db-role` accepts that for tables the login itself owns, and lists each one as a warning. PostgreSQL documents the [privilege inspection functions](https://www.postgresql.org/docs/16/functions-info.html#FUNCTIONS-INFO-ACCESS-TABLE).

## Rehearse the buyer journey locally

Run `tests/integration/test_appsumo_buyer.py` alone in a clean checkout without an environment file. Use an isolated PostgreSQL instance on `127.0.0.1` and a new, fully migrated, empty database named `launch_buyer_<32 lower-case hex digits>_test`. Generate a fresh UUID in hex for each run. The disposable instance needs permission to create a temporary role and switch to it. The application connections use that role without superuser or RLS bypass privileges.

Set `ENVIRONMENT=test` with test-only authentication material and no real mail, carrier, billing or partner credentials. Use the same local PostgreSQL URL without parameters for `TEST_BUYER_DATABASE_URL`, `DATABASE_URL`, `TEST_DATABASE_URL` and `MIGRATION_DATABASE_URL`. Run from the backend directory.

```sh
python -m pytest -q -p no:cacheprovider tests/integration/test_appsumo_buyer.py
```

Confirm the test passes. A skip leaves this check open. The test exercises two workspaces through ASGI. It simulates partner responses, the mailbox, document enrichment, voice generation, carrier readiness and Redis. It sends silent audio through the browser gateway and verifies transcripts after a disconnect and a normal hang-up. The phone call and recording are fixtures. Discard the isolated database after the run. Use separate release checks for mailbox delivery, partner callbacks, live phone routing and stored audio.

## Rehearse license recovery on PostgreSQL 15

Run `tests/integration/test_appsumo_restore.py` alone. Two synthetic buyers activate one-time codes. Their database is then dumped and restored three times: after activation, after a withdrawal and after the owner resumes prepaid service. Every stage starts a new process with an empty simulated cache and signs both buyers in again. The CI job `License recovery (PostgreSQL 15)` runs the same steps.

| After | First buyer | Second buyer |
|---|---|---|
| Activation | 10 included and 3 purchased minutes | 10 included |
| Withdrawal | 3 purchased minutes, paused | 10 included |
| The owner's own choice to resume | 3 purchased minutes, usable | 10 included |

**Match the production version.** Production runs PostgreSQL 15. Use a version 15 server with `pg_dump` and `pg_restore` 15. The test accepts newer tools, so check the versions yourself. A pass on version 16 does not establish the version 15 result.

**Use a server that serves nothing else.** The test creates and drops databases and roles. It removes only what it created and can identify, but a name alone never proves ownership. Start a separate temporary server on `127.0.0.1` with synthetic data only. Work in a clean checkout without an environment file. Leave provider, mail, carrier and billing settings unset.

The commands below are for a POSIX shell in the backend directory, with the project's Python packages installed. `PG15_BIN` is the folder with the version 15 programs. `RECOVERY_DIR` is a new private folder outside the checkout.

1. Start the server and confirm the three versions. Stop if one is not 15.

```sh
export RECOVERY_DIR="$(mktemp -d)" PGHOST=127.0.0.1 PGPORT=45415 PGUSER=recovery
"$PG15_BIN/initdb" -D "$RECOVERY_DIR/server" -U "$PGUSER" -A trust -E UTF8 --no-locale
"$PG15_BIN/pg_ctl" -D "$RECOVERY_DIR/server" -l "$RECOVERY_DIR/server.log" -w \
  -o "-p $PGPORT -c listen_addresses=127.0.0.1 -c unix_socket_directories=" start
"$PG15_BIN/psql" -d postgres -Atc "SHOW server_version"
"$PG15_BIN/pg_dump" --version
"$PG15_BIN/pg_restore" --version
```

2. Create the empty database from the project's schema and migrations. One schema grant needs the `authenticated` role, which cannot sign in.

```sh
DATABASE="launch_buyer_$(python -c 'import uuid; print(uuid.uuid4().hex)')_test"
"$PG15_BIN/psql" -d postgres -q -v ON_ERROR_STOP=1 \
  -c "CREATE ROLE authenticated NOLOGIN NOSUPERUSER NOBYPASSRLS" \
  -c "CREATE DATABASE $DATABASE TEMPLATE template0"
"$PG15_BIN/psql" -d "$DATABASE" -q -v ON_ERROR_STOP=1 -f database/complete_schema.sql
export DATABASE_URL="postgresql://$PGUSER@$PGHOST:$PGPORT/$DATABASE"
alembic stamp 0008_tenant_voice_tuning
alembic upgrade head
```

3. Run both tests. All four database settings must be the same local URL without parameters. The signing secret is random and lasts for this run.

```sh
export TEST_DATABASE_URL="$DATABASE_URL" TEST_BUYER_DATABASE_URL="$DATABASE_URL"
export MIGRATION_DATABASE_URL="$DATABASE_URL" TALKY_BACKUP_PG_BIN="$PG15_BIN" ENVIRONMENT=test
export JWT_SECRET="$(python -c 'import secrets; print(secrets.token_hex(48))')"
python -m pytest -q -s --tb=line -p no:cacheprovider tests/integration/test_appsumo_restore.py
```

4. Require `2 passed` with nothing skipped. Allow four to eight minutes on a laptop. A skip names the missing setting or tool and leaves this check open. The summary shows three restores, six sign-ins and counts only. The supplied database is only read and stays empty, so it can be used again.

5. Confirm nothing was left. This must list only your own database.

```sh
"$PG15_BIN/psql" -d postgres -Atc "SELECT datname FROM pg_database WHERE datname LIKE 'launch_buyer_%'"
"$PG15_BIN/psql" -d postgres -Atc "SELECT count(*) FROM pg_roles WHERE rolname ~ '^(buyer|restored)_http_'"
```

The second answer must be 0. Then stop this one server and remove its folder. Check the printed path first, because this deletes the folder.

```sh
"$PG15_BIN/pg_ctl" -D "$RECOVERY_DIR/server" -m fast -w stop
echo "$RECOVERY_DIR"
rm -r "$RECOVERY_DIR"
```

**If it fails,** keep the server running and read the last line. It gives the stage, the place in the test and the status codes, never codes, passwords or rows. An interrupted run can leave copies behind. They disappear with this server, so do not search other servers for similar names. Keep activation closed until the cause is known.

This rehearsal simulates Redis, mail and voice, and the database owner performs the operator steps. It does not test the production service account, the backup storage or a restore of real data.

## Rehearse one-time codes privately

Use this option only when the marketplace agrees to code redemption and its refund process. Keep every switch off by default. Automatic activation needs `APPSUMO_ENABLED` and `APPSUMO_INTAKE_ENABLED`. Code mode also needs `APPSUMO_CODE_REDEMPTION_ENABLED=true`, an exact `APPSUMO_PRODUCT_ID`, and the published catalog. In code mode, partner sign-in and webhook activation are disabled. Choose the route before distributing anything. Changing modes with outstanding licenses or refunds needs a separate reconciliation plan.

Use a private directory outside every checkout. Limit access to the operator, keep the folder off shared drives, and encrypt storage and transfers. On Unix require a private directory and a file accessible only by its owner. On Windows review the inherited permissions before generation. Never paste codes into a terminal command, issue, URL, screenshot or support reply. Store the unmodified original and its digest separately. Each unquoted ASCII row uses the header `product_id,version,code`. A file contains 1 to 5,000 unique codes for one product and one effective offer version.

From the backend directory, run the following with a synthetic catalog and isolated test database. Choose a new CSV path for each batch. Generation refuses to overwrite an existing file. Generation and validation work offline and return only the product, version, count and SHA-256 digest.

```sh
python -m scripts.appsumo_codes generate "$BATCH_FILE" --product "$APPSUMO_PRODUCT_ID" --version "$OFFER_VERSION" --count 2
python -m scripts.appsumo_codes validate "$BATCH_FILE"
```

Compare the product, exact catalog limits, number of codes, file digest and intended database with the approved record. Provide the operator database URL privately. Import requires `APPSUMO_CODE_REDEMPTION_ENABLED`. Only the scoped references are stored in the database. Importing a batch grants no tenant minutes.

```sh
python -m scripts.appsumo_codes import "$BATCH_FILE" --approve "$REVIEWED_SHA256"
```

1. Sign in as a recently verified workspace owner. Open `/appsumo`, enter the code and check the workspace, plan and limits. Confirm that the allowance is unchanged before confirmation.
2. Confirm in the same session. Check that the included allowance appears once and that a second workspace cannot use the code. Unknown, already used and withdrawn codes should all be rejected without showing private details.
3. Investigate any unexpected response before retrying. Compare the receipt with the private batch record. An unavailable database, duplicate or conflicting version must be resolved before distribution.
4. To withdraw codes, privately prepare a separate file containing **only the intended rows**, retaining the original header. Validate and separately review that file and its digest. Revocation processes **every row supplied**, including activated licenses, as a refund. It can withdraw access and does not issue money to a buyer. Reconcile refunds with the partner separately. Verify both affected users and an unaffected workspace after withdrawal. Revocation remains available to the operator when code entry is disabled.

```sh
python -m scripts.appsumo_codes validate "$WITHDRAWAL_FILE"
python -m scripts.appsumo_codes revoke "$WITHDRAWAL_FILE" --approve "$WITHDRAWAL_SHA256"
```

For a repeatable reviewer exercise, follow the buyer setup above with **a new empty database** and run `tests/integration/test_appsumo_reviewer.py` alone. Two signed-in owners try to confirm the same synthetic code simultaneously. The exercise also checks password recovery, access from a second session, independent campaign controls, isolation of calls and recordings, logout and revocation. All reviewer accounts are disposable. Keep real reviewer access and its expiry in a separate, authorized review environment.

## Verify call admission

Use a separate disposable, fully migrated local PostgreSQL database with a name ending in `_test`. Set `TEST_DATABASE_URL` to its loopback URL. To exercise the real reservation script as well as the simulated store, point `TEST_DEAL_REDIS_URL` at a dedicated passwordless Redis-compatible test instance on a numeric loopback address with an explicit port and a nonzero database number. Keep the instance private and empty.

```sh
python -m pytest -q -s tests/integration/test_appsumo_metering.py tests/integration/test_appsumo_parallel.py
```

Check both stores, independent workspaces, mixed call lengths and interrupted attempts. A pending estimate may increase but cannot shrink during a recheck. A missing reservation or missing cost blocks further admission until the store can verify capacity. Browser rehearsals use their own limits. Only phone sessions consume phone slots. Displayed usage advances by complete minutes, while the remaining talk time is measured in seconds. Compare the account ledger with an authorized phone call before publishing these terms.

## Connect the partner in a test environment for automatic activation

Configure the existing HTTPS frontend and API origins first. Include the frontend in the exact allowed origins. Use the same trusted site for browser cookies. Set the product ID, webhook signing material and OIDC client credentials using the deployment's secret manager. Check reverse-proxy and telemetry redaction for callback query strings, browser cookies and webhook signatures before testing. Enable `APPSUMO_ENABLED` and `APPSUMO_INTAKE_ENABLED` only in the intended environment.

| Partner setting | Path on the HTTPS API origin |
|---|---|
| Signed delivery | `POST /api/v1/billing/appsumo/webhooks` |
| Redemption link | `GET /api/v1/auth/appsumo/redeem` |
| Registered callback | `GET /api/v1/auth/appsumo/callback` |
| Back-channel logout | `POST /api/v1/auth/appsumo/logout` |

### Verify a cancelled sign-in

This app uses AppSumo to prove a purchase. The buyer signs in separately to Talklee and chooses a workspace. No AppSumo sign-in creates a local sign-in session or a persistent login cookie. Until confirmation, a pending claim depends on the original identity proof.

Configure the [back-channel logout endpoint](https://docs.licensing.appsumo.com/sign-in/sign-in__reference.html) on the partner app. Use the exact HTTPS URL with no trailing slash. Do not forward a browser session or use an IP allowlist. Apply request size limits and trust forwarded client addresses only from the configured proxy. Keep invalid message counts separate from general traffic limits so an invalid request cannot block an authenticated notification.

1. Start two separate confirmations for one test buyer. Leave both unconfirmed. Confirm a different test buyer can continue independently.
2. Use an approved test notification. Check for HTTP 200 with `Cache-Control: no-store`, no redirect and no new session. The same notification ID must be refused. Test a wrong issuer and audience separately.
3. Refresh both pending views. The previous confirmations must be unusable, including when the notification precedes the callback or shares the same issue second. A newer proof can start a new confirmation.
4. Verify an activated license and its balance survive sign-out. A signed license change governs refunds. Ordinary Talklee sessions and paid minutes are independent of the partner sign-in.

The database stores a digest of the partner subject and the highest sign-out time for that subject. It also stores digests of notification IDs for replay checks. They expire after 15 minutes and are removed on later deliveries. The endpoint stores no raw identity, sign-out message or license key. Include these records in the retention review.

### Verify log privacy before accepting a test order

Both browser entry points can receive short-lived credentials in the query string. Request logging happens at more than one layer. Check the CDN, load balancer, API proxy, access and error logs, error reports and retained traces in a non-customer test environment. Keep the request line, full URL, query, referrer, redirect location, request body, session cookies and signing headers out of recorded fields. Keep the route class, response status, duration and a server-assigned request ID for diagnosis.

The NGINX [logging module](https://nginx.org/en/docs/http/ngx_http_log_module.html) supports a minimal named format. The default combined format records the request line. The [request URI variable](https://nginx.org/en/docs/http/ngx_http_core_module.html#var_request_uri) includes arguments. Do not copy either into a partner callback log. The API site in `backend/deploy/infra/nginx` already logs every sign-in and connection request by path only, without its query or referrer, and writes no error line for them. Use the example below for any other proxy in front of the API. Keep the existing routing and transport controls.

```nginx
# In the http context
map $uri $talky_license_operation {
    default                                other;
    ~^/api/v1/auth/appsumo/redeem/?$       redeem;
    ~^/api/v1/auth/appsumo/callback/?$     callback;
    ~^/api/v1/auth/appsumo/logout/?$       logout;
    ~^/api/v1/billing/appsumo/webhooks/?$  delivery;
}
log_format talky_api_minimal escape=json
    '{"time":"$time_iso8601","id":"$request_id","operation":"$talky_license_operation",'
    '"status":$status,"seconds":$request_time}';
```

Review the effective `access_log` directives on the API virtual host and any child locations. An extra safe log cannot protect a second destination that still receives raw requests. Review the [error log](https://nginx.org/en/docs/ngx_core_module.html#error_log) separately, including upstream failures. Keep licensing disabled if unfiltered copies remain.

1. Use different synthetic markers for the redemption ticket, state, authorization code and signature. Never use real keys, a real buyer or a payment event for this check.
2. Send controlled requests to the reviewed test origin. Include denial, bad state, invalid signature and an isolated upstream failure. Confirm no grant or account change.
3. Match the expected requests by time, route class and request ID. Search the captured records privately for every marker, including encoded forms. A missing request or missing log source is inconclusive.
4. Retain only the revision, destinations checked, request counts, status classes, time range and pass or fail result. Recheck after changes to the proxy, tracing or logging configuration.

Use [AppSumo's webhook guide](https://docs.licensing.appsumo.com/webhook/webhook__connect.html), [signature requirements](https://docs.licensing.appsumo.com/webhook/webhook__security.html), [redemption flow](https://docs.licensing.appsumo.com/sign-in/sign-in__redeem.html) and [test procedure](https://docs.licensing.appsumo.com/sign-in/sign-in__testing.html). A signed test acknowledgment does not award minutes. For entitlement checks use approved test licenses with realistic terms in a separate account and database.

Verify fresh registration, email confirmation, existing login, MFA, the workspace confirmation prompt and a second attempt on a different workspace. Compare the buyer's screen and staff view to the same license and ledger. Exercise duplicate, late and reordered events, upgrades with old references, refunds, payment declines, exhaustion and renewal. Confirm ordinary subscription behavior separately.

### Separate the development and verified listing checks

In [development mode](https://docs.licensing.appsumo.com/sign-in/sign-in__testing.html), the partner does not grant the license scope. Exercise the start URL twice with a synthetic ticket on an approved, isolated HTTPS origin. Inspect each first redirect without following it. The destination must be the registered issuer's authorization endpoint with the correct client, redirect URI, license scope and unchanged ticket. The state, nonce and PKCE challenge must differ between attempts. A foreign issuer must not start authorization. Keep URLs and cookies out of evidence. Use the simulated token, denial, expiry and duplicate-license cases in the local tests.

This implementation uses the [partner subject](https://docs.licensing.appsumo.com/sign-in/sign-in__overview.html) to prove purchase ownership. The user authenticates separately with the application, including its normal account verification, and expressly chooses the workspace. It does not offer a general-purpose AppSumo login. Confirm this handoff with the partner before review. If a separate sign-in button is required, keep the listing closed until that path and its session logout have been reviewed and tested.

After verification, confirm the product association and registered [redemption URL](https://docs.licensing.appsumo.com/sign-in/sign-in__redeem.html). Repeat with partner-approved orders and webhook deliveries. Compare the buyer, staff and partner records across activation, denial, changes and deactivation. Retain timestamps and outcomes in private evidence. A working redirect or a simulated purchase cannot establish this result.

## Compare a complete partner snapshot

Normalize a private export to one current reference per lifetime license, including deactivated licenses. Exclude old references replaced during a tier change. The JSON root contains `product_id` and a non-empty `current` array. Each row contains only `license_key` (UUID), `partner_plan_name`, `tier`, `status` (active, inactive or deactivated) and `refunded` (boolean). A refund is valid only for a deactivated license. Use a consistent cutoff and allow delivered events to settle. Do not put the export in source control or support tickets.

```sh
python -m scripts.appsumo_offer reconcile "$PRIVATE_SNAPSHOT"
```

The command uses a read-only, repeatable-read transaction. Exit 0 means the snapshot matched. Exit 1 means there are discrepancies. Exit 2 means the check could not be confirmed. Row numbers start at 1 within the array. Compare unknown references and missing rows privately. An active unclaimed license is waiting for buyer confirmation. A matching snapshot is one piece of launch evidence and says nothing about provider costs or payments.

## If verification fails

Pause the listing in AppSumo and set `APPSUMO_INTAKE_ENABLED=false`. Leave `APPSUMO_ENABLED=true`, so refunds are still processed. After the first license is linked, never return to a version without migration 0111: it would let a buyer whose license was withdrawn use paused minutes. Preserve the database history and the approved snapshot. Review unexpected events with the partner and reconcile any missed deliveries before resuming. Never issue credits, transfer a workspace, change a stored tier or replay a payment solely from a discrepancy report. Use a reviewed forward migration for database repairs.

## Cost checks and monitoring

Use the [cost and monitoring guide](appsumo_costs.md) for the private offer projection, verified invoice assignments, visibility limits and optional call alerts. Reconcile provider statements separately from customer minute balances.
