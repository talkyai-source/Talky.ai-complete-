# Checking supplier costs and a proposed offer

Keep private inputs, terminal output and approval records outside the repository. Run these commands from the backend directory using the release interpreter. The projection works without a database. Only the supplier command's `record` action can save statement lines. None of these commands change a license, debit a customer or contact a payment or voice provider.

## Forecast the offer

Start with the versioned catalog in [Activation and reconciliation](appsumo_activation.md). Run `python -m scripts.appsumo_offer validate "$CATALOG"` and copy the full SHA-256 into the assumptions file. Any edit to the catalog requires a fresh validation. Prepare a second private UTF-8 JSON document. Use the names below, preserve case and omit all other fields. The two files are each limited to 512 KiB.

| Field | Expected input |
|---|---|
| `product_id`, `catalog_sha256`, `currency` | The same positive product number, the exact lowercase file digest and `USD`. |
| `sale_at`, `horizon_months`, `payout_delay_days` | One sale timestamp with UTC offset, an integer from 1 through 1,200 and an integer from 0 through 3,650. Use separate projections for cohorts sold at different times. |
| `seller_fraction` | The share paid to the seller on retained sales, greater than zero and no greater than one. |
| `fee_per_sale_usd`, `fee_per_refund_usd`, `onboarding_per_sale_usd` | Charges incurred once for each sale, each refund and each initial setup respectively. Include costs already incurred serving buyers who later return the product. Exclude fees already deducted from the seller share. |
| `fixed_monthly_usd` | Monthly fixed overhead allocated to this cohort once. |
| `support_per_active_month_usd`, `hosting_per_active_month_usd` | Recurring expenses per retained buyer. Keep fixed overhead separate. |
| `cost_per_minute_usd` | An object with `stt`, `llm`, `tts`, `realtime`, `carrier` and `other`. Convert invoiced units to the same minute basis. Account for the actual mix of voice modes. Exclude costs paid directly by customers. The sum must be positive. |
| `tiers` | An array covering every effective version offered at the sale time exactly once. |

Each row in `tiers` needs the exact `version`, a positive integer `sold`, positive one-time `price_usd`, `refund_fraction` from zero through one, and the three integer minute estimates below. Supply `topup_net_usd_per_minute` after fees, before service costs. Enter zero when the offer excludes top-ups. Usage exceeding the allowance requires approved top-ups and a positive net rate.

* `minutes_per_refund` counts included minutes used before a refund. Allocate this cost once per returned sale.
* `representative_minutes` counts monthly minutes per retained buyer. Include any extras.
* `high_minutes` must be at least the representative value and includes any extras.

Quote every monetary amount and fraction as an unsigned decimal string. Use at most ten digits before the decimal point and nine after it. Enter integers without quotes for counts, limits and calendar offsets. Use explicit zeroes for verified zero costs.

```sh
python -m scripts.appsumo_economics --catalog "$CATALOG" --assumptions "$ASSUMPTIONS" > "$PRIVATE_PROJECTION"
```

Check exit status before using the output. Keep both file digests with the review. Run at least a representative cohort, a higher refund case and an extended horizon. Revisit the projection whenever rates, the product mix or deal terms change.

### Reading the projection

All retained buyers remain active for the entire horizon. The calculation uses fractional expected refunds. The gross refund amount is shown separately and withdrawn once before the seller share is applied. One payout settles at the end of the stated day. Charges for each service month are reserved in advance, including an anniversary that falls on the payout date. A short month uses its last day and the next anniversary returns to the original day when available. Dates follow UTC.

The calculation shows expected use, heavy use and use of every included minute with no top-up receipts. The first cash requirement ignores future top-up receipts. Horizon cash counts net top-up receipts in the month of usage, plus the seller payout only if settled before the horizon ends. The balance including a pending payout is shown separately. Tier contributions exclude the cohort's single fixed cost. A positive monthly burn consumes the one-time proceeds. A null month count means there is no positive modeled monthly burn. It gives no guarantee about future solvency. Check any initial shortfall separately.

The model assumes constant rates, no churn among retained buyers and one settlement schedule. Review cash timing separately if the actual agreement uses installments, holdbacks, credits, tax adjustments, step pricing or another usage policy. Pair the result with real invoices and an owner decision. A synthetic projection cannot approve an offer.

## Attribute a supplier statement

Use an authorized platform operator and the intended, backed-up database. The database operator running the import must independently verify the reviewer and file approval. The operator UUID records the responsible account. It does not authenticate the person at the terminal. Use a private directory, a verified line-level supplier export of at most 32 MiB and a normalized UTF-8 allocation of at most 8 MiB. Keep the source untouched. Independently match each charge to the supplier usage reference, actual call and workspace. Account-wide totals alone cannot establish ownership.

| Allocation field | Meaning |
|---|---|
| `supplier` | Stable lowercase supplier identifier, starting with a letter, using letters, digits, underscores or hyphens. Maximum 40 characters. |
| `account_reference`, `invoice_reference` | Stable supplier account and statement references. Do not use a credential or email. |
| `source_sha256`, `operator_id` | Lowercase SHA-256 of the exact source and the verified, currently active platform administrator's canonical UUID. |
| `period_start`, `period_end` | ISO timestamp with offset and seconds. Start is inclusive and end is exclusive. The period must be closed before import. |
| `currency`, `total_usd`, `unassigned_usd` | `USD`, the final positive charge total and the amount with no supported allocation. Use the decimal format above. The entire statement must balance. |
| `lines` | Between 1 and 10,000 supported attributions. Every row needs `usage_reference`, `tenant_id`, `call_id`, `occurred_at`, `component` and `amount_usd`. |

Use the supplier's immutable component-level usage reference, unique across that supplier account. Never invent new references to import the same charge twice. References start with a letter or digit and permit letters, digits, period, underscore, colon, slash and hyphen, up to 160 characters. Use canonical lowercase UUIDs. The positive charge must fall within the statement and between the matched call's start and end. Test calls, open calls and records with no reliable timestamp cannot establish a match. Valid components are `stt`, `llm`, `tts`, `realtime` and `carrier`. Do not split a charge using estimates. Reconcile discounts or credits in the source before import. Keep unsupported amounts unassigned. Do not submit an entirely unmatched statement here.

```sh
python -m scripts.appsumo_costs validate "$ALLOCATION" --source "$SOURCE"
python -m scripts.appsumo_costs match "$ALLOCATION" --source "$SOURCE"
python -m scripts.appsumo_costs record "$ALLOCATION" --source "$SOURCE" --approve "$REVIEWED_ALLOCATION_SHA256"
python -m scripts.appsumo_costs verify "$ALLOCATION" --source "$SOURCE"
```

Validation is offline. Match uses read-only repeatable-read access via `DATABASE_URL`. The allocation pins the source bytes. Approve only the exact reviewed allocation digest. The importer checks balances, call ownership, time bounds, operator status and duplicates in one transaction. The database checks the complete assignment again before commit. Exact repeats verify the saved rows and write nothing. Reusing an invoice, source file or charge under different details fails. After a timeout, run verify before any further action. Resolve disputes against the private evidence, preserve every receipt and use a reviewed correction process. Never delete a record to make a retry succeed.

The staff panel shows only the selected workspace's matched subtotal over the last 30 days by usage time. Unassigned costs and estimated provider events remain separate. The event feed may overlap the same calls. Never add the two totals. A missing statement can mean no matching lines, insufficient access or incomplete coverage. A zero bill cannot be inferred. The database retains digests, matched identifiers, timestamps, component, amounts and responsible operator. Keep the private documents under the approved retention policy.

## Operational alerts

Configure the monitor process only after reviewing its thresholds. A group with no settings stays inactive. An incomplete group, unreadable data or an invalid limit needs attention. These checks send no provider requests and cannot stop calls or change balances.

| Process settings | Signal |
|---|---|
| `TALKY_MONITOR_PROVIDER_MAX_FAILURE_PERCENT`, `TALKY_MONITOR_PROVIDER_MIN_ATTEMPTS` | Per-component failures divided by recorded successes and failures in this minute and nine previous UTC minutes. Connections, cancellations and incomplete streams appear separately. Only sufficiently sampled components are evaluated. Late or dropped observations limit coverage. |
| `TALKY_MONITOR_CALL_FAILURE_PERCENT`, `TALKY_MONITOR_MIN_FINISHED_CALLS` | Finished non-test calls with failed call or processing status. Busy and unanswered outcomes remain distinct. |
| `TALKY_MONITOR_CALL_MINUTES_24H` | Measured seconds on finished non-test calls compared with the approved minute limit. |
| `TALKY_MONITOR_COST_USD_24H`, `TALKY_MONITOR_COST_USD_PER_MINUTE` | Estimated variable cost from the same durations and a reviewed blended per-minute expense. The comparison uses unrounded values. Invoice totals belong in the separate statement review. |

Percentage limits are whole numbers from 1 through 100. Counts and minute limits must be positive integers. Both cost settings must be positive decimal amounts. An exact threshold triggers an alert. A minimum sample has to be met before a rate can pass or fail. Call checks cover records created in the last 24 hours. They become unavailable above 100,000 non-test records or when the bounded query fails. Missing durations on answered or completed calls prevent a healthy usage or spend result. Known usage above the limit still triggers an alert.

Rehearse each alert with synthetic data. Verify a delivered notice in the approved channel, acknowledge it, restore the signal, confirm the failing marker clears and record the outcome. Keep private routing details out of reports.
