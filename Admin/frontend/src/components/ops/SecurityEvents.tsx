import { useCallback, useEffect, useState } from 'react';
import { TenantFilter } from '../TenantFilter';
import { ConfirmDialog, Facts, Field, OpsCard, ReadState, Saved, Table } from './OpsUi';
import { useConfirmedAction, useOpsRead } from './ops-hooks';
import { when, words } from './ops-format';
import {
    escalateSecurityEvent, getSecurityEvent, listSecurityEvents, openSecurityAlerts, overdueSecurityAlerts,
    resolveSecurityEvent, SECURITY_PAGE, type SecurityEvent,
} from '../../lib/ops-api';

const closed = (status: string) => status === 'resolved' || status === 'false_positive';

export function SecurityEvents() {
    const [status, setStatus] = useState('');
    const [severity, setSeverity] = useState('');
    const [tenant, setTenant] = useState('');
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
    const load = useCallback(() => listSecurityEvents({ status, severity, tenant_id: tenant, user_query: person, offset }),
        [status, severity, tenant, person, offset]);
    const read = useOpsRead(load);
    const open = useOpsRead(openSecurityAlerts);
    const overdue = useOpsRead(overdueSecurityAlerts);
    const loadOne = useCallback(() => getSecurityEvent(selected), [selected]);
    const detail = useOpsRead(selected ? loadOne : null);
    const action = useConfirmedAction();
    const reload = () => { read.reload(); detail.reload(); open.reload(); overdue.reload(); };

    const resolve = (event: SecurityEvent) => action.open({
        title: 'Mark as resolved?', message: `"${event.title}" will be closed.`, confirmLabel: 'Resolve',
        reasonLabel: 'What was done?', run: (notes) => resolveSecurityEvent(event.event_id, notes), done: reload,
    });
    const escalate = (event: SecurityEvent) => action.open({
        title: 'Escalate this event?', message: `"${event.title}" will be marked as escalated to the senior team.`, confirmLabel: 'Escalate',
        reasonLabel: 'Why does it need escalating?', run: (reason) => escalateSecurityEvent(event.event_id, reason), done: reload,
    });
    const choose = (label: string, value: string, set: (value: string) => void, values: string[]) => (
        <Field label={label}>
            <select className="filter-select" value={value} onChange={(event) => { set(event.target.value); setOffset(0); }}>
                <option value="">All</option>
                {values.map((item) => <option key={item} value={item}>{words(item)}</option>)}
            </select>
        </Field>
    );

    return (
        <>
            <Saved action={action} />
            <OpsCard title="Waiting now">
                <ReadState read={open} what="the open count">
                    {(counts) => <Facts items={[['Open critical', counts.critical_count], ['Open high', counts.high_count]]} />}
                </ReadState>
                <ReadState read={overdue} what="the overdue count">
                    {(counts) => <Facts items={[['Past their deadline (all severities)', counts.overdue_count]]} />}
                </ReadState>
            </OpsCard>
            <OpsCard title="Security events">
                <div className="ops-toolbar">
                    {choose('Status', status, setStatus, ['open', 'investigating', 'escalated', 'resolved', 'false_positive'])}
                    {choose('Severity', severity, setSeverity, ['CRITICAL', 'HIGH', 'MEDIUM', 'LOW', 'INFO'])}
                    <TenantFilter includeArchived value={tenant} onChange={(value) => { setTenant(value); setOffset(0); }}
                        label="Workspace" searchLabel="Find a workspace" emptyLabel="All workspaces" />
                    <Field label="Person (name or email)"><input className="search-input" type="search" maxLength={255} value={typed} onChange={(event) => setTyped(event.target.value)} /></Field>
                </div>
                <ReadState read={read} what="the security events" empty={(rows) => rows.length === 0} emptyText="No events match.">
                    {(rows) => (
                        <Table label="Security events" head={['When', 'What', 'Severity', 'Status', 'Deadline', 'Action']}>
                            {rows.map((event) => (
                                <tr key={event.event_id}>
                                    <td>{when(event.created_at)}</td>
                                    <td>{event.title}<div className="ops-muted">{words(event.event_type)}</div></td>
                                    <td>{words(event.severity)}</td>
                                    <td>{words(event.status)}</td>
                                    <td>{when(event.sla_deadline)}</td>
                                    <td><button className="btn btn-secondary" onClick={() => setSelected(event.event_id)}>Details</button></td>
                                </tr>
                            ))}
                        </Table>
                    )}
                </ReadState>
                <div className="ops-actions">
                    <button className="btn btn-secondary" disabled={offset === 0 || read.loading} onClick={() => setOffset(offset - SECURITY_PAGE)}>Previous</button>
                    <span>Page {offset / SECURITY_PAGE + 1}</span>
                    <button className="btn btn-secondary" disabled={(read.data?.length ?? 0) < SECURITY_PAGE} onClick={() => setOffset(offset + SECURITY_PAGE)}>Next</button>
                </div>
            </OpsCard>
            {selected && (
                <OpsCard title="Event details" actions={<button className="btn btn-secondary" onClick={() => setSelected('')}>Close</button>}>
                    <ReadState read={detail} what="the event">
                        {(event) => (
                            <>
                                <Facts items={[
                                    ['What', event.title], ['Description', event.description], ['Severity', words(event.severity)], ['Status', words(event.status)],
                                    ['When', when(event.created_at)], ['Deadline', when(event.sla_deadline)], ['Found by', words(event.detection_source)],
                                    ['Workspace', event.tenant_id], ['Person', event.user_id], ['System did', event.auto_action_taken],
                                    ['Resolved', when(event.resolved_at)], ['Notes', event.resolution_notes],
                                ]} />
                                {event.evidence && <pre className="ops-json">{JSON.stringify(event.evidence, null, 2)}</pre>}
                                {!closed(event.status) && (
                                    <div className="ops-actions">
                                        <button className="btn btn-primary" onClick={() => resolve(event)}>Resolve</button>
                                        {event.status !== 'escalated' && <button className="btn btn-secondary" onClick={() => escalate(event)}>Escalate</button>}
                                    </div>
                                )}
                            </>
                        )}
                    </ReadState>
                </OpsCard>
            )}
            <ConfirmDialog action={action} />
        </>
    );
}
