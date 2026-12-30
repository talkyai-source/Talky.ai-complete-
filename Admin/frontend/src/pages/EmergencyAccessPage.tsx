import { useCallback, useState, type FormEvent } from 'react';
import { Siren } from 'lucide-react';
import { ConfirmDialog, Facts, Field, OneTimeValue, OpsCard, OpsPage, ReadState, Saved, Table } from '../components/ops/OpsUi';
import { useConfirmedAction, useOpsRead } from '../components/ops/ops-hooks';
import { when, words } from '../components/ops/ops-format';
import {
    approveEmergency, denyEmergency, endEmergencySession, getEmergency, listEmergency, requestEmergency,
    reviewEmergency, startEmergencySession, type EmergencyCreated, type EmergencySummary,
} from '../lib/ops-api';

const SCENARIOS = ['security_incident', 'platform_admin_lockout', 'compliance_investigation', 'disaster_recovery'];

export function EmergencyAccessPage() {
    return (
        <OpsPage icon={<Siren />} title="Emergency access" description="A record of who asked for extra access, why, and who agreed. An approved session does not open anything by itself yet.">
            <Content />
        </OpsPage>
    );
}

function Content() {
    const [filter, setFilter] = useState('pending');
    const load = useCallback(() => listEmergency(filter), [filter]);
    const read = useOpsRead(load);
    const [selected, setSelected] = useState<{ id: string; summary: EmergencySummary | null } | null>(null);
    const [reference, setReference] = useState('');
    const [created, setCreated] = useState<EmergencyCreated | null>(null);

    return (
        <>
            <OpsCard title="Requests">
                <div className="ops-toolbar">
                    <Field label="Show">
                        <select className="filter-select" value={filter} onChange={(event) => setFilter(event.target.value)}>
                            <option value="pending">Waiting for approval</option>
                            <option value="">All requests</option>
                        </select>
                    </Field>
                </div>
                <ReadState read={read} what="the requests" empty={(data) => data.requests.length === 0}
                    emptyText={filter === 'pending' ? 'No request is waiting.' : 'There are no requests.'}>
                    {(data) => (
                        <Table label="Requests" head={['Asked', 'Reason type', 'Why', 'Status', 'Approvals', 'Action']}>
                            {data.requests.map((row) => (
                                <tr key={row.request_id}>
                                    <td>{when(row.created_at)}</td>
                                    <td>{words(row.scenario)}</td>
                                    <td>{row.justification}</td>
                                    <td>{words(row.status)}</td>
                                    <td>{row.approvals} of {row.approvers_required}</td>
                                    <td><button className="btn btn-secondary" onClick={() => setSelected({ id: row.request_id, summary: row })}>Open</button></td>
                                </tr>
                            ))}
                        </Table>
                    )}
                </ReadState>
                <form className="ops-toolbar" onSubmit={(event) => { event.preventDefault(); setSelected({ id: reference.trim(), summary: null }); }}>
                    <Field label="Open a request by its reference">
                        <input className="form-input" name="reference" value={reference} onChange={(event) => setReference(event.target.value)} />
                    </Field>
                    <button type="submit" className="btn btn-secondary" disabled={!reference.trim()}>Open request</button>
                </form>
            </OpsCard>
            {selected && <Request key={selected.id} id={selected.id} summary={selected.summary}
                close={() => setSelected(null)} changed={read.reload} />}
            {created && (
                <div className="info-banner" role="status">
                    Request sent. Keep this reference: <code className="ops-secret">{created.request_id}</code>. It needs {created.approvals_required} approval(s)
                    before {when(created.expires_at)}.{' '}
                    <button className="btn btn-secondary" onClick={() => setSelected({ id: created.request_id, summary: null })}>Open it</button>
                </div>
            )}
            <NewRequest sent={(value) => { setCreated(value); read.reload(); }} />
        </>
    );
}

function NewRequest({ sent }: { sent: (value: EmergencyCreated) => void }) {
    const [scenario, setScenario] = useState(SCENARIOS[0]);
    const [justification, setJustification] = useState('');
    const [access, setAccess] = useState('');
    const action = useConfirmedAction();
    const list = access.split(/[\n,]+/).map((item) => item.trim()).filter(Boolean);
    const submit = (event: FormEvent) => {
        event.preventDefault();
        let answer: EmergencyCreated | undefined;
        action.open({
            title: 'Send this request?', message: `Emergency access for: ${words(scenario)}. Other staff must approve it within one hour.`,
            confirmLabel: 'Send request',
            run: async () => {
                const result = await requestEmergency({ scenario, justification: justification.trim(), requested_access: list });
                answer = result.data;
                return result;
            },
            done: () => { setJustification(''); setAccess(''); if (answer) sent(answer); },
        });
    };
    return (
        <OpsCard title="New request">
            <Saved action={action} />
            <form className="ops-form" onSubmit={submit}>
                <Field label="Reason type">
                    <select className="filter-select" value={scenario} onChange={(event) => setScenario(event.target.value)}>
                        {SCENARIOS.map((value) => <option key={value} value={value}>{words(value)}</option>)}
                    </select>
                </Field>
                <Field label="Access you need" help="One per line or separated by commas.">
                    <textarea className="form-input" name="access" rows={2} value={access} onChange={(event) => setAccess(event.target.value)} />
                </Field>
                <div className="ops-wide">
                    <Field label="Why you need it" help="At least 20 characters.">
                        <textarea className="form-input" name="justification" rows={3} value={justification} onChange={(event) => setJustification(event.target.value)} />
                    </Field>
                </div>
                <div className="ops-wide"><button type="submit" className="btn btn-primary" disabled={justification.trim().length < 20 || list.length === 0}>Send request</button></div>
            </form>
            <ConfirmDialog action={action} />
        </OpsCard>
    );
}

function Request({ id, summary, close, changed }: { id: string; summary: EmergencySummary | null; close: () => void; changed: () => void }) {
    const load = useCallback(() => getEmergency(id), [id]);
    const detail = useOpsRead(load);
    const action = useConfirmedAction();
    const [code, setCode] = useState('');
    const [token, setToken] = useState<{ value: string; expires: string } | null>(null);
    const [note, setNote] = useState('');
    const reload = () => { detail.reload(); changed(); };
    const data = detail.data;
    const status = data?.status ?? summary?.status;

    const approve = () => {
        let message = '';
        action.open({
            title: 'Approve this request?',
            message: `${data ? `Reason given: ${data.justification}` : 'You cannot read the reason here. Ask the person who made the request before approving.'} Approving helps give them extra access.`,
            confirmLabel: 'Approve', once: true,
            run: async () => {
                const sent = code.trim();
                setCode('');
                const result = await approveEmergency(id, sent);
                if (result.data) {
                    message = result.data.fully_approved ? 'The request is now fully approved.'
                        : `Your approval is recorded: ${result.data.approvals_received} of ${result.data.approvals_required}.`;
                }
                return result;
            },
            done: () => { setNote(message); reload(); },
        });
    };
    const deny = () => action.open({
        title: 'Deny this request?', message: 'The person will not get the access.', confirmLabel: 'Deny', variant: 'danger',
        reasonLabel: 'Why is it denied?', run: (reason) => denyEmergency(id, reason), done: reload,
    });
    const start = () => {
        let session: { value: string; expires: string } | undefined;
        action.open({
            title: 'Start the emergency session?',
            message: 'The session token is shown only once, and only one session can be started for this request.',
            confirmLabel: 'Start session', variant: 'danger',
            run: async () => {
                const result = await startEmergencySession(id);
                if (result.data) session = { value: result.data.session_token, expires: result.data.expires_at };
                return result;
            },
            done: () => { if (session) setToken(session); reload(); },
        });
    };
    const end = () => action.open({
        title: 'End the session now?', message: 'The emergency session stops early.', confirmLabel: 'End session',
        reasonLabel: 'Why is it ending?', run: (reason) => endEmergencySession(id, reason), done: () => { setToken(null); reload(); },
    });
    const review = () => action.open({
        title: 'Save the review?', message: 'Your notes are saved as the review of this emergency access.', confirmLabel: 'Save review',
        reasonLabel: 'Review notes', run: (notes) => reviewEmergency(id, notes), done: reload,
    });

    return (
        <OpsCard title="Request" actions={<button className="btn btn-secondary" onClick={close}>Close</button>}>
            <Saved action={action} />
            {note && <div className="success-banner" role="status">{note}</div>}
            {token && <OneTimeValue label="Session token" value={token.value} onDone={() => setToken(null)}
                warning={`Copy it now. It cannot be shown again. It ends ${when(token.expires)}. Do not paste it into chats or email.`} />}
            <ReadState read={detail} what="the request details">
                {(request) => (
                    <Facts items={[
                        ['Reference', request.request_id], ['Status', words(request.status)], ['Reason type', words(request.scenario)],
                        ['Why', request.justification], ['Access asked for', request.requested_access.join(', ')], ['Asked by', request.requestor_id],
                        ['Asked', when(request.created_at)], ['Approvals', `${request.approvals.length} of ${request.approvers_required}`],
                        ['Approved', when(request.approved_at)], ['Ends', when(request.expires_at)],
                        ['Session started', when(request.session_created_at)], ['Session ended', when(request.session_terminated_at)],
                        ['Reviewed', when(request.reviewed_at)], ['Review notes', request.review_notes ?? '-'],
                    ]} />
                )}
            </ReadState>
            {status === 'pending' && (
                <div className="ops-toolbar">
                    <Field label="Your 6-digit authenticator code" help="Needed to approve.">
                        <input className="form-input" name="code" type="password" inputMode="numeric" autoComplete="new-password"
                            value={code} onChange={(event) => setCode(event.target.value)} />
                    </Field>
                    <button className="btn btn-primary" disabled={!code.trim()} onClick={approve}>Approve</button>
                    <button className="btn btn-danger" onClick={deny}>Deny</button>
                </div>
            )}
            <div className="ops-actions">
                {data?.status === 'approved' && !data.session_created_at && <button className="btn btn-primary" onClick={start}>Start session</button>}
                {data?.status === 'approved' && !data.session_created_at && <button className="btn btn-danger" onClick={deny}>Withdraw approval</button>}
                {data?.session_created_at && !data.session_terminated_at && <button className="btn btn-secondary" onClick={end}>End session</button>}
                {data && data.status !== 'pending' && !data.reviewed_at && <button className="btn btn-secondary" onClick={review}>Add review</button>}
            </div>
            <ConfirmDialog action={action} />
        </OpsCard>
    );
}
