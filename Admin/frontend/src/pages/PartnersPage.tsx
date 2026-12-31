import { useCallback, useEffect, useRef, useState, type FormEvent } from 'react';
import { Handshake } from 'lucide-react';
import { Field, OpsCard, OpsPage, ReadState, Table } from '../components/ops/OpsUi';
import { useOpsRead } from '../components/ops/ops-hooks';
import { api } from '../lib/api';
import { serverMessage } from '../lib/staff-api';
import { useDialogFocus } from '../lib/use-dialog-focus';
import {
    getPartnerLimits, listPartners, savePartnerLimits, PARTNER_LIMIT_FIELDS, PARTNER_PAGE,
    type Partner, type PartnerLimits, type PartnerLimitsBody,
} from '../lib/partner-api';
import '../components/StaffDialog.css';

const STATUS = { active: 'Active', suspended: 'Suspended', pending_deletion: 'Waiting to be deleted', unknown: 'Not known' };

/** The partners and, for each, the call limits over all of its workspaces. */
export function PartnersPage() {
    return (
        <OpsPage icon={<Handshake />} title="Partners" description="Partners and the call limits over all of their workspaces.">
            <PartnerList />
        </OpsPage>
    );
}

function PartnerList() {
    const [typed, setTyped] = useState('');
    const [asked, setAsked] = useState({ q: '', page: 1 });
    const load = useCallback(() => listPartners(asked.q, asked.page), [asked]);
    const read = useOpsRead(load);
    const [open, setOpen] = useState<Partner | null>(null);
    const [saved, setSaved] = useState<string | null>(null);
    const pages = Math.max(1, Math.ceil((read.data?.total ?? 0) / PARTNER_PAGE));

    const search = (event: FormEvent) => {
        event.preventDefault();
        setAsked({ q: typed.trim(), page: 1 });
    };

    return (
        <>
            {saved && <div className="success-banner" role="status">{saved}</div>}
            <OpsCard title="Partners" note={read.data ? `${read.data.total} in total` : undefined}>
                <form className="ops-toolbar" onSubmit={search}>
                    <Field label="Search partners"><input className="search-input" maxLength={255} value={typed} onChange={(event) => setTyped(event.target.value)} /></Field>
                    <button type="submit" className="btn btn-secondary">Search</button>
                </form>
                <ReadState read={read} what="the partners" empty={(data) => data.items.length === 0}
                    emptyText={asked.q ? 'No partner matches this search.' : 'There are no partners.'}>
                    {(data) => (
                        <Table label="Partners" head={['Partner', 'Status', 'Workspaces', 'Actions']}>
                            {data.items.map((partner) => (
                                <tr key={partner.id}>
                                    <td>{partner.name}</td>
                                    <td style={{ whiteSpace: 'nowrap' }}>{STATUS[partner.status] ?? STATUS.unknown}</td>
                                    <td>{partner.tenant_count}</td>
                                    <td><button className="btn btn-secondary" style={{ whiteSpace: 'nowrap' }} aria-label={`Limits for ${partner.name}`}
                                        onClick={() => { setSaved(null); setOpen(partner); }}>Limits</button></td>
                                </tr>
                            ))}
                        </Table>
                    )}
                </ReadState>
                {pages > 1 && <div className="ops-actions">
                    <button type="button" className="btn btn-secondary" disabled={asked.page <= 1 || read.loading}
                        onClick={() => setAsked((now) => ({ ...now, page: now.page - 1 }))}>Previous page</button>
                    <span>Page {asked.page} of {pages}</span>
                    <button type="button" className="btn btn-secondary" disabled={asked.page >= pages || read.loading}
                        onClick={() => setAsked((now) => ({ ...now, page: now.page + 1 }))}>Next page</button>
                </div>}
            </OpsCard>
            {open && <PartnerLimitsDialog partner={open} onClose={() => setOpen(null)}
                onSaved={(message) => { setOpen(null); setSaved(message); }} />}
        </>
    );
}

/** Only the limits the server applies to calls. The others are sent back as they were read. */
const EDITED = [
    ['aggregate_concurrent_calls', 'Calls at once'],
    ['aggregate_calls_per_minute', 'Calls per minute'],
    ['aggregate_calls_per_hour', 'Calls per hour'],
    ['aggregate_calls_per_day', 'Calls per day'],
] as const;
type Form = Record<(typeof EDITED)[number][0], string>;

const toForm = (limits: PartnerLimits) =>
    Object.fromEntries(EDITED.map(([name]) => [name, String(limits[name])])) as Form;

/** Why a typed number cannot be saved, or an empty string. */
function problem(form: Form, name: keyof Form): string {
    const value = form[name].trim();
    if (!/^\d+$/.test(value) || Number(value) < 1 || Number(value) > 1_000_000_000) return 'Enter a whole number from 1.';
    if (name === 'aggregate_calls_per_hour' && Number(value) < Number(form.aggregate_calls_per_minute)) return 'Cannot be below calls per minute.';
    if (name === 'aggregate_calls_per_day' && Number(value) < Number(form.aggregate_calls_per_hour)) return 'Cannot be below calls per hour.';
    return '';
}

/** Mounted inside OpsPage, which drops it on every sign-in change. */
function PartnerLimitsDialog({ partner, onClose, onSaved }: {
    partner: Partner; onClose: () => void; onSaved: (message: string) => void;
}) {
    const root = useRef<HTMLDivElement>(null);
    const mounted = useRef(false), pending = useRef(false);
    const [generation] = useState(() => api.getAuthGeneration());
    const [limits, setLimits] = useState<PartnerLimits | null>(null);
    const [form, setForm] = useState<Form | null>(null);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [sending, setSending] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [attempt, setAttempt] = useState(0);
    const owns = useCallback(() => mounted.current && generation === api.getAuthGeneration(), [generation]);
    useDialogFocus(true, root, onClose, sending);

    useEffect(() => {
        mounted.current = true;
        return () => { mounted.current = false; };
    }, []);
    useEffect(() => {
        let live = true;
        void getPartnerLimits(partner.account_id).then((res) => {
            if (!live || !owns()) return;
            if (res.error || res.data?.partner_id !== partner.account_id || typeof res.data.aggregate_concurrent_calls !== 'number') {
                setLoadError(res.error ? serverMessage(res.error) : 'The partner limits are incomplete.');
                return;
            }
            setLoadError(null);
            setLimits(res.data);
            setForm(toForm(res.data));
        });
        return () => { live = false; };
    }, [owns, attempt, partner.account_id]);

    const before = limits ? toForm(limits) : null;
    const changed = Boolean(form && before && EDITED.some(([name]) => form[name] !== before[name]));
    const valid = Boolean(form && EDITED.every(([name]) => !problem(form, name)));

    const submit = async (event: FormEvent) => {
        event.preventDefault();
        if (!limits || !form || !changed || !valid || pending.current) return;
        pending.current = true;
        setSending(true);
        setError(null);
        const read = limits as unknown as PartnerLimitsBody;
        const body: PartnerLimitsBody = {};
        for (const name of PARTNER_LIMIT_FIELDS) if (read[name] !== undefined) body[name] = read[name];
        for (const [name] of EDITED) body[name] = Number(form[name]);
        const res = await savePartnerLimits(partner.account_id, body);
        if (!owns()) return;
        pending.current = false;
        setSending(false);
        if (res.error || res.data?.partner_id !== partner.account_id) {
            setError(res.error ? serverMessage(res.error) : 'The server did not confirm this. Close this and open it again to check.');
            return;
        }
        onSaved(`Limits saved for ${partner.name}.`);
    };

    return (
        <div className="modal-overlay" onClick={() => { if (!sending) onClose(); }}>
            <div className="modal-content staff-dialog" role="dialog" aria-modal="true" aria-labelledby="partner-limits-title" ref={root} tabIndex={-1} onClick={(event) => event.stopPropagation()}>
                <h3 id="partner-limits-title" className="modal-title" style={{ overflowWrap: 'anywhere' }}>Partner limits - {partner.name}</h3>
                {loadError ? <div className="error-banner" role="alert">
                    <p>{loadError}</p>
                    <button type="button" onClick={() => setAttempt((count) => count + 1)}>Retry</button>
                </div> : !limits || !form ? <p role="status">Loading partner limits…</p> : <>
                    <p className="modal-description">{limits.is_default ? 'Standard limits.' : 'This partner has own limits.'}</p>
                    <p className="modal-description">These are totals over all workspaces of this partner. At a limit, calls wait and go out later. Nothing is lost.</p>
                </>}
                <form onSubmit={(event) => void submit(event)}>
                    {form && EDITED.map(([name, label]) => {
                        const wrong = problem(form, name);
                        return (
                            <div className="form-group" key={name}>
                                <label htmlFor={`partner-limit-${name}`}>{label}</label>
                                <input id={`partner-limit-${name}`} className="form-input" type="number" inputMode="numeric" value={form[name]} disabled={sending}
                                    aria-invalid={wrong ? true : undefined} aria-describedby={wrong ? `partner-limit-${name}-problem` : undefined}
                                    onChange={(event) => { const value = event.target.value; setForm((now) => now && { ...now, [name]: value }); }} />
                                {wrong && <span className="form-help" style={{ color: 'var(--text-red)' }} id={`partner-limit-${name}-problem`}>{wrong}</span>}
                            </div>
                        );
                    })}
                    {error && <div className="error-banner" role="alert"><p>{error}</p></div>}
                    <div className="modal-actions">
                        <button type="button" className="btn btn-secondary" onClick={onClose} disabled={sending}>Cancel</button>
                        <button type="submit" className="btn btn-primary" disabled={sending || !changed || !valid}>{sending ? 'Saving...' : 'Save partner limits'}</button>
                    </div>
                </form>
            </div>
        </div>
    );
}
