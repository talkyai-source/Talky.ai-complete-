import { useCallback, useEffect, useState } from 'react';
import { ScrollText } from 'lucide-react';
import { TenantFilter } from '../components/TenantFilter';
import { ConfirmDialog, Facts, Field, OpsCard, OpsPage, ReadState, Saved, Table } from '../components/ops/OpsUi';
import { useConfirmedAction, useOpsRead } from '../components/ops/ops-hooks';
import { dayBound, saveFile, when, words } from '../components/ops/ops-format';
import {
    AUDIT_PAGE, auditEventCounts, auditFailedLogins, exportAudit, getAuditEntry, listAudit, verifyAudit,
} from '../lib/ops-api';

const counts30 = () => auditEventCounts(30);
const failed7 = () => auditFailedLogins(7);

export function AuditLogPage() {
    return (
        <OpsPage icon={<ScrollText />} title="Audit log" description="Who did what, and when.">
            <Content />
        </OpsPage>
    );
}

function Content() {
    const [from, setFrom] = useState('');
    const [to, setTo] = useState('');
    const [tenant, setTenant] = useState('');
    const [severity, setSeverity] = useState('');
    const [group, setGroup] = useState('');
    const [type, setType] = useState('');
    const [typed, setTyped] = useState('');
    const [person, setPerson] = useState('');
    const [offset, setOffset] = useState(0);
    const [selected, setSelected] = useState('');
    useEffect(() => {
        const next = typed.trim();
        if (next === person) return;
        const timer = setTimeout(() => { setPerson(next); setOffset(0); }, 300);
        return () => clearTimeout(timer);
    }, [typed, person]);
    const load = useCallback(() => listAudit({
        start_date: dayBound(from), end_date: dayBound(to, true), tenant_id: tenant, severity, event_group: group, event_type: type, user_query: person, offset,
    }), [from, to, tenant, severity, group, type, person, offset]);
    const read = useOpsRead(load);
    const counts = useOpsRead(counts30);
    const failed = useOpsRead(failed7);
    const loadOne = useCallback(() => getAuditEntry(selected), [selected]);
    const detail = useOpsRead(selected ? loadOne : null);
    const action = useConfirmedAction();
    const [check, setCheck] = useState<{ busy: boolean; text?: string; bad?: boolean }>({ busy: false });
    const [exportNote, setExportNote] = useState('');

    const verify = async () => {
        if (check.busy) return;
        setCheck({ busy: true });
        const { data, error } = await verifyAudit();
        if (error || !data) setCheck({ busy: false, bad: true, text: error?.message ?? 'The check did not return an answer.' });
        else setCheck({ busy: false, bad: !data.valid, text: data.valid
            ? `The log is intact. ${data.entries_checked} entries checked.`
            : `The log is NOT intact: ${data.errors.length} problem(s) in ${data.entries_checked} entries. First problem at entry ${data.errors[0]?.event_id}. Tell an engineer.` });
    };
    const download = () => {
        const params = { start_date: dayBound(from)!, end_date: dayBound(to, true)!, tenant_id: tenant };
        action.open({
            title: 'Export the audit log?',
            message: `A file with entries from ${from} to ${to}${tenant ? ' for the chosen workspace' : ''}. Only the dates and workspace filters are used. Keep the file private. The export is recorded.`,
            confirmLabel: 'Export file',
            run: async () => {
                const blob = await exportAudit(params);
                saveFile(blob, `audit-log-${from}-to-${to}.csv`);
                setExportNote((await blob.text()).includes('Export truncated at')
                    ? 'The file is not complete: it stopped at 10,000 entries. Choose a shorter period.' : '');
                return {};
            },
        });
    };
    const choose = (label: string, value: string, set: (value: string) => void, values: string[]) => (
        <Field label={label}>
            <select className="filter-select" value={value} onChange={(event) => { set(event.target.value); setOffset(0); }}>
                <option value="">All</option>
                {values.map((item) => <option key={item} value={item}>{words(item)}</option>)}
            </select>
        </Field>
    );
    const date = (label: string, value: string, set: (value: string) => void) => (
        <Field label={label}><input className="form-input" type="date" max="9999-12-31" name={label.toLowerCase()} value={value} onChange={(event) => { set(event.target.value); setOffset(0); }} /></Field>
    );
    const badRange = Boolean(from && to && from > to);

    return (
        <>
            <Saved action={action} />
            <OpsCard title="Summary">
                <ReadState read={failed} what="the failed sign-ins">
                    {(data) => (
                        <>
                            <Facts items={[['Failed sign-ins, last 7 days', data.total_failed], ['From different addresses', data.unique_ips], ['Blocked because the account was locked', data.blocked_attempts]]} />
                            <p className="ops-muted">Attempts with an email that has no account are not counted.</p>
                        </>
                    )}
                </ReadState>
                <ReadState read={counts} what="the event counts" empty={(data) => Object.keys(data.events_by_type).length === 0} emptyText="Nothing was recorded in the last 30 days.">
                    {(data) => (
                        <details>
                            <summary>Entries per type, last 30 days</summary>
                            <Table label="Entries per type" head={['Type', 'Entries']}>
                                {Object.entries(data.events_by_type).map(([name, count]) => <tr key={name}><td>{words(name)}</td><td>{count}</td></tr>)}
                            </Table>
                        </details>
                    )}
                </ReadState>
                <div className="ops-actions">
                    <button className="btn btn-secondary" disabled={check.busy} onClick={() => void verify()}>{check.busy ? 'Checking…' : 'Check the log is intact'}</button>
                </div>
                {check.text && <div className={check.bad ? 'error-banner' : 'success-banner'} role="alert">{check.text}</div>}
            </OpsCard>
            <OpsCard title="Entries">
                <div className="ops-toolbar">
                    {date('From', from, setFrom)}
                    {date('To', to, setTo)}
                    <TenantFilter includeArchived value={tenant} onChange={(value) => { setTenant(value); setOffset(0); }}
                        label="Workspace" searchLabel="Find a workspace" emptyLabel="All workspaces" />
                    {choose('Group', group, setGroup, ['login', 'role_change', 'billing_change', 'suspension'])}
                    {choose('Type', type, setType, Object.keys(counts.data?.events_by_type ?? {}).sort())}
                    {choose('Severity', severity, setSeverity, ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'])}
                    <Field label="Person (name or email)"><input className="search-input" type="search" maxLength={255} value={typed} onChange={(event) => setTyped(event.target.value)} /></Field>
                    <button className="btn btn-secondary" disabled={!dayBound(from) || !dayBound(to) || badRange} onClick={download}>Export</button>
                </div>
                <p className="ops-muted">To export, choose both dates.</p>
                {badRange && <div className="error-banner" role="alert"><p>The From date is after the To date.</p></div>}
                {exportNote && <div className="info-banner" role="alert">{exportNote}</div>}
                <ReadState read={read} what="the audit log" empty={(rows) => rows.length === 0} emptyText="No entries match.">
                    {(rows) => (
                        <Table label="Audit entries" head={['When', 'Who', 'What', 'Severity', 'Action']}>
                            {rows.map((entry) => (
                                <tr key={entry.event_id}>
                                    <td>{when(entry.event_time)}</td>
                                    <td>{entry.actor_name ?? '-'}</td>
                                    <td>{words(entry.action)}{entry.description && <div className="ops-muted">{entry.description}</div>}</td>
                                    <td>{words(entry.severity)}</td>
                                    <td><button className="btn btn-secondary" onClick={() => setSelected(entry.event_id)}>Details</button></td>
                                </tr>
                            ))}
                        </Table>
                    )}
                </ReadState>
                <div className="ops-actions">
                    <button className="btn btn-secondary" disabled={offset === 0 || read.loading} onClick={() => setOffset(offset - AUDIT_PAGE)}>Previous</button>
                    <span>Page {offset / AUDIT_PAGE + 1}</span>
                    <button className="btn btn-secondary" disabled={(read.data?.length ?? 0) < AUDIT_PAGE || offset >= 10000} onClick={() => setOffset(offset + AUDIT_PAGE)}>Next</button>
                </div>
            </OpsCard>
            {selected && (
                <OpsCard title="Entry details" actions={<button className="btn btn-secondary" onClick={() => setSelected('')}>Close</button>}>
                    <ReadState read={detail} what="the entry">
                        {(entry) => (
                            <>
                                <Facts items={[
                                    ['When', when(entry.event_time)], ['Who', entry.actor_name], ['What', words(entry.action)], ['Type', words(entry.event_type)],
                                    ['Severity', words(entry.severity)], ['Description', entry.description], ['Workspace', entry.tenant_id],
                                    ['Item', entry.resource_type ? `${words(entry.resource_type)} ${entry.resource_id ?? ''}` : null],
                                    ['Network address', entry.ip_address], ['Browser', entry.user_agent],
                                ]} />
                                {([['Before', entry.before_state], ['After', entry.after_state], ['More', entry.metadata]] as const).map(([name, value]) => value && (
                                    <div key={name}><strong>{name}</strong><pre className="ops-json">{JSON.stringify(value, null, 2)}</pre></div>
                                ))}
                            </>
                        )}
                    </ReadState>
                </OpsCard>
            )}
            <ConfirmDialog action={action} />
        </>
    );
}
