import { useCallback, useRef, useState } from 'react';
import { api } from '../lib/api';
import { isLicenseReview, observedCost, type LicenseReview } from '../lib/appsumo-review';
import { useAdminRead } from '../lib/use-admin-read';
import { AppSumoLicenseSearch } from './AppSumoLicenseSearch';
import { TenantFilter } from './TenantFilter';
import './AppSumoReviewCard.css';

const utc = (date: string) => new Date(date).toISOString().slice(0, 19).replace('T', ' ') + ' UTC';
const kindNames: Record<string, string> = {
    bind: 'Linked', purchase: 'Purchased', activate: 'Activated', deactivate: 'Deactivated',
    resume: 'Prepaid resumed', upgrade: 'Upgraded', downgrade: 'Downgraded', migrate: 'Migrated',
};
const movementNames = { topup: 'Top-ups', refund: 'Refunds', dispute: 'Disputes', adjustment: 'Adjustments' };

export function AppSumoReviewCard() {
    const [open, setOpen] = useState(false);
    const [tenant, setTenant] = useState('');
    return <section className="card as-review" aria-label="AppSumo licenses">
        <div className="card-header">
            <h2 className="card-title">AppSumo licenses</h2>
            <button type="button" className="btn btn-secondary btn-sm" aria-expanded={open} aria-controls="license-review"
                onClick={() => { setOpen(!open); setTenant(''); }}>{open ? 'Close review' : 'Review workspace'}</button>
        </div>
        <div className="card-body" id="license-review" hidden={!open}>
            {open && <>
                <AppSumoLicenseSearch onOpen={setTenant} />
                <TenantFilter value={tenant} onChange={setTenant} selectId="license-workspace" includeArchived
                    label="License workspace" searchLabel="Search license workspaces" emptyLabel="Select a workspace" />
                {tenant && <Workspace key={tenant} tenant={tenant} />}
            </>}
        </div>
    </section>;
}

function Workspace({ tenant }: { tenant: string }) {
    const [offset, setOffset] = useState(0);
    return <Page key={offset} tenant={tenant} offset={offset} onPage={setOffset} />;
}

function Page({ tenant, offset, onPage }: { tenant: string; offset: number; onPage: (offset: number) => void }) {
    // A repeated effect can share the same pending read only within this page and session.
    const pending = useRef<{ generation: number; read: ReturnType<typeof api.getAppSumoReview> } | null>(null);
    const load = useCallback(() => {
        const generation = api.getAuthGeneration();
        if (pending.current?.generation === generation) return pending.current.read;
        const read = api.getAppSumoReview(tenant, offset).finally(() => {
            if (pending.current?.read === read) pending.current = null;
        });
        pending.current = { generation, read };
        return read;
    }, [tenant, offset]);
    const validate = useCallback((value: unknown) => isLicenseReview(value, tenant, offset), [tenant, offset]);
    const report = useAdminRead<unknown>(load, null, validate);
    if (report.loading) return <p role="status">Checking license records…</p>;
    if (report.error || !isLicenseReview(report.data, tenant, offset)) {
        return <div className="error-banner inline" role="alert">
            <p>License records could not be verified. Refresh before making a decision.</p>
            <button className="btn btn-secondary" onClick={() => void report.refresh()}>Retry</button>
        </div>;
    }
    const view = report.data;
    return <div className="as-review-content">
        <div className="as-review-line">
            <h3>{view.workspace}</h3>
            <button className="btn btn-secondary btn-sm" onClick={() => void report.refresh()}>Refresh records</button>
        </div>
        {view.license ? <>
            <Details report={view} />
            <div className="as-review-line">
                <h3>License history</h3>
                <div className="as-review-line">
                    <button className="btn btn-secondary btn-sm" disabled={!offset}
                        onClick={() => onPage(Math.max(0, offset - 25))}>Newer events</button>
                    <button className="btn btn-secondary btn-sm" disabled={view.next_offset === null}
                        onClick={() => { if (view.next_offset !== null) onPage(view.next_offset); }}>Older events</button>
                </div>
            </div>
            <div className="table-container" role="region" aria-label="License history">
                <table className="data-table" aria-label="License events">
                    <thead><tr>{['Occurred', 'Event', 'Version', 'Result', 'Source', 'Recorded'].map(title => <th key={title} scope="col">{title}</th>)}</tr></thead>
                    <tbody>{view.history.map((row, i) => <tr key={offset + i}>
                        <td data-title="Occurred">{utc(row.occurred_at)}</td>
                        <td data-title="Event">{row.refund ? 'Refunded' : kindNames[row.event_kind]}</td>
                        <td data-title="Version">{row.version}</td>
                        <td data-title="Result">{row.result === 'stale' ? 'Ignored as stale' : row.result}</td>
                        <td data-title="Source">{row.actor_id ?? 'AppSumo'}</td>
                        <td data-title="Recorded">{utc(row.recorded_at)}</td>
                    </tr>)}</tbody>
                </table>
            </div>
        </> : <p>No AppSumo license is linked to this workspace.</p>}
    </div>;
}

function Details({ report }: { report: LicenseReview }) {
    const { license, usage, current, costs } = report;
    if (!license || !costs) return null;
    return <>
        <dl className="as-review-stats">
            <div><dt>License</dt><dd>{license.state === 'active' ? 'Active' : 'Deactivated'}</dd></div>
            <div><dt>Tier {license.tier}</dt><dd>{license.partner_plan_name}</dd></div>
            <div><dt>Version</dt><dd>{license.version}</dd></div>
            <div><dt>Linked</dt><dd>{utc(license.bound_at)}</dd></div>
            {current && <div><dt>Monthly minutes</dt><dd>{current.minutes}</dd></div>}
            {usage && <>
                <div><dt>Minutes used this period</dt><dd>{usage.used_minutes}</dd></div>
                <div><dt>Included minutes left</dt><dd>{usage.included_minutes_left}</dd></div>
                <div><dt>Purchased minutes left</dt><dd>{usage.purchased_minutes_left}</dd></div>
            </>}
            {report.renews_at && <div><dt>Next allowance reset</dt><dd>{utc(report.renews_at)}</dd></div>}
        </dl>
        {report.status === 'paused' && <p>Calling is paused. An administrator of this workspace can opt into prepaid calling.</p>}
        {license.paid_resumed_at && <p>Prepaid calling resumed {utc(license.paid_resumed_at)}.</p>}
        {current && <p>Up to {current.users} seats, {current.agents} active agents, {current.campaigns} campaigns and {current.concurrent_calls} simultaneous calls. {current.allow_topups ? 'Top-ups allowed.' : 'Top-ups unavailable.'}</p>}
        <div>
            <h3>Workspace activity over the last 30 days</h3>
            <p>{utc(costs.starts_at)} to {utc(costs.ends_at)} across all plans on this workspace.</p>
        </div>
        {report.movements.length ? <dl className="as-review-stats">
            {report.movements.map(row => <div key={row.kind}><dt>{movementNames[row.kind]} ({row.entries})</dt>
                <dd>{row.minutes > 0 ? '+' : ''}{row.minutes} min</dd></div>)}
        </dl> : <p>No minute ledger entries in this period.</p>}
        <div className="as-review-cost">
            <h4>Supplier charges matched to calls</h4>
            {costs.assigned ? <>
                <p><strong>{costs.assigned.subtotal_usd} USD</strong> · {costs.assigned.calls} {costs.assigned.calls === 1 ? 'call' : 'calls'} · {costs.assigned.lines} {costs.assigned.lines === 1 ? 'line' : 'lines'} from {costs.assigned.statements} {costs.assigned.statements === 1 ? 'statement' : 'statements'}</p>
                <p>This subtotal excludes unmatched charges. Provider events below may cover the same calls. Keep the amounts separate.</p>
            </> : <p>No matched statement lines are available for this period. Total cost is unknown.</p>}
        </div>
        <div className="as-review-cost">
            <h4>Observed provider costs</h4>
            <p><strong>{observedCost(costs)}</strong> · {costs.priced_events} of {costs.observed_events} {costs.observed_events === 1 ? 'event' : 'events'} priced · {costs.linked_calls} {costs.linked_calls === 1 ? 'call' : 'calls'} linked</p>
            <p>Coverage is {costs.coverage}. Missing events and prices leave gaps. Check the supplier statement before reconciling charges.</p>
        </div>
    </>;
}
