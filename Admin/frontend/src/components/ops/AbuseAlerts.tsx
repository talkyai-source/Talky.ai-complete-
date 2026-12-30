import { useCallback, useState } from 'react';
import { TenantFilter } from '../TenantFilter';
import { ConfirmDialog, Facts, Field, OpsCard, ReadState, Saved, Table } from './OpsUi';
import { useConfirmedAction, useOpsRead } from './ops-hooks';
import { when, words } from './ops-format';
import { AbuseRules } from './AbuseRules';
import { getAbuseEvent, listAbuseEvents, resolveAbuseEvent, type AbuseEvent } from '../../lib/ops-api';

export function AbuseAlerts() {
    const [hours, setHours] = useState(168);
    const [severity, setSeverity] = useState('');
    const [openOnly, setOpenOnly] = useState(true);
    const [tenant, setTenant] = useState('');
    const [selected, setSelected] = useState('');
    const load = useCallback(() => listAbuseEvents({ hours, severity, unresolved_only: openOnly || undefined, tenant_id: tenant }),
        [hours, severity, openOnly, tenant]);
    const read = useOpsRead(load);
    const loadOne = useCallback(() => getAbuseEvent(selected), [selected]);
    const detail = useOpsRead(selected ? loadOne : null);
    const action = useConfirmedAction();

    const resolve = (event: AbuseEvent, falseAlarm: boolean) => action.open({
        title: falseAlarm ? 'Mark as a false alarm?' : 'Mark as handled?',
        message: `${words(event.event_type)} for ${event.tenant_name ?? 'this workspace'}. This closes the alert. It does not undo anything the system already did.`,
        confirmLabel: falseAlarm ? 'Mark as false alarm' : 'Mark as handled',
        reasonLabel: 'What did you find?',
        run: (notes) => resolveAbuseEvent(event.id, { notes, false_positive: falseAlarm }),
        done: () => { read.reload(); detail.reload(); },
    });

    return (
        <>
            <Saved action={action} />
            <OpsCard title="Alerts" note={read.data ? `${read.data.length} shown` : undefined}>
                <div className="ops-toolbar">
                    <Field label="Period">
                        <select className="filter-select" value={hours} onChange={(event) => setHours(Number(event.target.value))}>
                            <option value={24}>Last 24 hours</option><option value={168}>Last 7 days</option><option value={720}>Last 30 days</option>
                        </select>
                    </Field>
                    <Field label="Severity">
                        <select className="filter-select" value={severity} onChange={(event) => setSeverity(event.target.value)}>
                            <option value="">All</option>
                            {['critical', 'high', 'medium', 'low'].map((value) => <option key={value} value={value}>{words(value)}</option>)}
                        </select>
                    </Field>
                    <TenantFilter includeArchived value={tenant} onChange={setTenant} label="Workspace" searchLabel="Find a workspace" emptyLabel="All workspaces" />
                    <label className="ops-field ops-check"><input type="checkbox" checked={openOnly} onChange={(event) => setOpenOnly(event.target.checked)} />Only not handled</label>
                </div>
                <ReadState read={read} what="the alerts" empty={(rows) => rows.length === 0} emptyText="No alerts match.">
                    {(rows) => (
                        <Table label="Abuse alerts" head={['When', 'Workspace', 'What', 'Severity', 'System did', 'Handled', 'Action']}>
                            {rows.map((event) => (
                                <tr key={event.id}>
                                    <td>{when(event.created_at)}</td>
                                    <td>{event.tenant_name ?? event.tenant_id}</td>
                                    <td>{words(event.event_type)}</td>
                                    <td>{words(event.severity)}</td>
                                    <td>{words(event.action_taken)}</td>
                                    <td>{event.resolved_at ? when(event.resolved_at) : 'Not yet'}</td>
                                    <td><button className="btn btn-secondary" onClick={() => setSelected(event.id)}>Details</button></td>
                                </tr>
                            ))}
                        </Table>
                    )}
                </ReadState>
            </OpsCard>
            {selected && (
                <OpsCard title="Alert details" actions={<button className="btn btn-secondary" onClick={() => setSelected('')}>Close</button>}>
                    <ReadState read={detail} what="the alert">
                        {(event) => (
                            <>
                                <Facts items={[
                                    ['Workspace', event.tenant_name ?? event.tenant_id], ['What', words(event.event_type)], ['Severity', words(event.severity)],
                                    ['When', when(event.created_at)], ['System did', words(event.action_taken)], ['Measured', event.trigger_value], ['Limit', event.threshold_value],
                                    ['Number called', event.phone_number_called], ['Country', event.destination_country], ['Call', event.call_id],
                                    ['Handled', when(event.resolved_at)], ['Note', event.resolution_notes], ['False alarm', event.false_positive ? 'Yes' : null],
                                ]} />
                                {event.action_details && <pre className="ops-json">{JSON.stringify(event.action_details, null, 2)}</pre>}
                                {!event.resolved_at && (
                                    <div className="ops-actions">
                                        <button className="btn btn-primary" onClick={() => resolve(event, false)}>Mark as handled</button>
                                        <button className="btn btn-secondary" onClick={() => resolve(event, true)}>False alarm</button>
                                    </div>
                                )}
                            </>
                        )}
                    </ReadState>
                </OpsCard>
            )}
            <AbuseRules tenant={tenant} />
            <ConfirmDialog action={action} />
        </>
    );
}
