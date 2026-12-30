import { useCallback, useEffect, useRef, useState, type FormEvent, type RefObject } from 'react';
import { api, type TenantListItem } from '../lib/api';
import {
    CALL_LIMIT_FIELDS, getCallLimits, saveCallLimits, serverMessage, putStandardCallLimits,
    type CallLimits, type CallLimitsBody,
} from '../lib/staff-api';
import { useDialogFocus } from '../lib/use-dialog-focus';
import { ConfirmationModal } from './ConfirmationModal';
import './StaffDialog.css';

/** Only the limits the server applies to calls. The others are sent back as they were read. */
function toForm(limits: CallLimits) {
    return {
        calls: String(limits.max_concurrent_calls),
        perMinute: String(limits.calls_per_minute),
        perHour: String(limits.calls_per_hour),
        perDay: String(limits.calls_per_day),
        minutes: String(limits.max_call_duration_seconds / 60),
        spend: limits.monthly_spend_cap === null ? '' : String(Number(limits.monthly_spend_cap)),
        allowed: (limits.allowed_country_codes ?? []).join(', '),
        blocked: (limits.blocked_country_codes ?? []).join(', '),
        prefixes: (limits.blocked_prefixes ?? []).join(', '),
        hoursOn: limits.respect_business_hours,
        from: (limits.business_hours_start ?? '').slice(0, 5),
        to: (limits.business_hours_end ?? '').slice(0, 5),
        zone: limits.business_hours_timezone ?? 'UTC',
    };
}
type Form = ReturnType<typeof toForm>;

const list = (text: string) => text.split(',').map((item) => item.trim().toUpperCase()).filter(Boolean);
const whole = (text: string, max: number) => /^\d+$/.test(text.trim()) && Number(text) >= 1 && Number(text) <= max;

/** A longer period cannot allow fewer calls. Checked once one of the three is edited. */
function orderProblems(form: Form, before: Form) {
    const edited = form.perMinute !== before.perMinute || form.perHour !== before.perHour || form.perDay !== before.perDay;
    return {
        perHour: edited && Number(form.perHour) < Number(form.perMinute) ? 'Cannot be below calls per minute.' : '',
        perDay: edited && Number(form.perDay) < Number(form.perHour) ? 'Cannot be below calls per hour.' : '',
    };
}

/** The read fields, with only the edited ones changed. */
function toBody(limits: CallLimits, form: Form): CallLimitsBody {
    const read = limits as unknown as CallLimitsBody;
    const body: CallLimitsBody = {};
    for (const name of CALL_LIMIT_FIELDS) if (read[name] !== undefined) body[name] = read[name];
    const before = toForm(limits);
    if (form.calls !== before.calls) body.max_concurrent_calls = Number(form.calls);
    if (form.perMinute !== before.perMinute) body.calls_per_minute = Number(form.perMinute);
    if (form.perHour !== before.perHour) body.calls_per_hour = Number(form.perHour);
    if (form.perDay !== before.perDay) body.calls_per_day = Number(form.perDay);
    if (form.minutes !== before.minutes) body.max_call_duration_seconds = Number(form.minutes) * 60;
    if (form.spend !== before.spend) body.monthly_spend_cap = form.spend.trim() ? Number(form.spend) : null;
    if (form.allowed !== before.allowed) body.allowed_country_codes = list(form.allowed);
    if (form.blocked !== before.blocked) body.blocked_country_codes = list(form.blocked);
    if (form.prefixes !== before.prefixes) body.blocked_prefixes = list(form.prefixes);
    if (form.hoursOn !== before.hoursOn) body.respect_business_hours = form.hoursOn;
    if (form.from !== before.from) body.business_hours_start = form.from || null;
    if (form.to !== before.to) body.business_hours_end = form.to || null;
    if (form.zone !== before.zone) body.business_hours_timezone = form.zone.trim();
    return body;
}

/** Staff read and change one customer's call limits: /admin/tenants/{id}/call-limits. */
export function CallLimitsDialog({ tenant, generation, onClose, onSaved, returnFocusFallback }: {
    tenant: TenantListItem;
    generation: number;
    onClose: () => void;
    onSaved: (message: string) => void;
    returnFocusFallback?: RefObject<HTMLElement | null>;
}) {
    const root = useRef<HTMLDivElement>(null);
    const mounted = useRef(false), pending = useRef(false);
    const [limits, setLimits] = useState<CallLimits | null>(null);
    const [form, setForm] = useState<Form | null>(null);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [sending, setSending] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [asking, setAsking] = useState(false);
    const [reason, setReason] = useState('');
    const [standardError, setStandardError] = useState<string | null>(null);
    const [attempt, setAttempt] = useState(0);
    const owns = useCallback(() => mounted.current && generation === api.getAuthGeneration(), [generation]);
    // While the question about standard limits is open, Escape belongs to it.
    useDialogFocus(true, root, () => { if (!asking) onClose(); }, sending, returnFocusFallback);

    useEffect(() => {
        mounted.current = true;
        return () => { mounted.current = false; };
    }, []);
    useEffect(() => {
        let live = true;
        void getCallLimits(tenant.id).then((res) => {
            if (!live || !owns()) return;
            if (res.error || res.data?.tenant_id !== tenant.id || typeof res.data.max_concurrent_calls !== 'number') {
                setLoadError(res.error ? serverMessage(res.error) : 'The call limits are incomplete.');
                return;
            }
            setLoadError(null);
            setLimits(res.data);
            setForm(toForm(res.data));
        });
        return () => { live = false; };
    }, [owns, attempt, tenant.id]);

    const before = limits ? toForm(limits) : null;
    const changed = Boolean(form && before && (Object.keys(form) as (keyof Form)[]).some((name) => form[name] !== before[name]));
    const order = form && before ? orderProblems(form, before) : { perHour: '', perDay: '' };
    const valid = Boolean(form && before && !order.perHour && !order.perDay
        && (form.perMinute === before.perMinute || whole(form.perMinute, 10_000))
        && (form.perHour === before.perHour || whole(form.perHour, 100_000))
        && (form.perDay === before.perDay || whole(form.perDay, 1_000_000))
        && (form.calls === before.calls || whole(form.calls, 1000))
        && (form.minutes === before.minutes || whole(form.minutes, 240))
        && (form.spend === before.spend || !form.spend.trim() || /^\d+(\.\d+)?$/.test(form.spend.trim())));

    const submit = async (event: FormEvent) => {
        event.preventDefault();
        if (!limits || !form || !changed || !valid || pending.current) return;
        pending.current = true;
        setSending(true);
        setError(null);
        const res = await saveCallLimits(tenant.id, toBody(limits, form));
        if (!owns()) return;
        pending.current = false;
        setSending(false);
        if (res.error || res.data?.tenant_id !== tenant.id) {
            setError(res.error ? serverMessage(res.error) : 'The server did not confirm this. Close this and open it again to check.');
            return;
        }
        onSaved(`Call limits saved for ${tenant.business_name}.`);
    };

    const applyStandard = async () => {
        if (pending.current) return;
        pending.current = true;
        setSending(true);
        setStandardError(null);
        const res = await putStandardCallLimits(tenant.id, reason.trim());
        if (!owns()) return;
        pending.current = false;
        setSending(false);
        if (res.error || typeof res.data?.changed !== 'boolean') {
            setStandardError(res.error ? serverMessage(res.error) : 'The server did not confirm this. Close this and open it again to check.');
            return;
        }
        onSaved(`${tenant.business_name} now has the standard call limits.`);
    };

    const text = (name: Exclude<keyof Form, 'hoursOn'>, label: string, help: string, type = 'text', mode?: 'numeric' | 'decimal', problem = '') => (
        <div className="form-group">
            <label htmlFor={`call-limit-${name}`}>{label}</label>
            <input id={`call-limit-${name}`} className="form-input" type={type} inputMode={mode} value={form?.[name] ?? ''} disabled={sending}
                aria-invalid={problem ? true : undefined}
                aria-describedby={[help && `call-limit-${name}-help`, problem && `call-limit-${name}-problem`].filter(Boolean).join(' ') || undefined}
                onChange={(event) => { const value = event.target.value; setForm((now) => now && { ...now, [name]: value }); }} />
            {help && <span className="form-help" id={`call-limit-${name}-help`}>{help}</span>}
            {problem && <span className="form-help" style={{ color: 'var(--text-red)' }} id={`call-limit-${name}-problem`}>{problem}</span>}
        </div>
    );

    return (
        <div className="modal-overlay" onClick={() => { if (!sending && !asking) onClose(); }}>
            <div className="modal-content staff-dialog" role="dialog" aria-modal="true" aria-labelledby="call-limits-title" ref={root} tabIndex={-1} onClick={(event) => event.stopPropagation()}>
                <h3 id="call-limits-title" className="modal-title">Call limits - {tenant.business_name}</h3>
                {loadError ? <div className="error-banner" role="alert">
                    <p>{loadError}</p>
                    <button type="button" onClick={() => setAttempt((count) => count + 1)}>Retry</button>
                </div> : !limits || !form ? <p role="status">Loading call limits…</p> : <>
                    <p className="modal-description">
                        {limits.is_default ? `Standard limits. The plan allows ${limits.max_concurrent_calls} calls at once.` : 'This customer has own limits.'}
                    </p>
                    {!limits.is_default && <button type="button" className="btn btn-secondary btn-sm" disabled={sending}
                        onClick={() => { setReason(''); setStandardError(null); setAsking(true); }}>Use standard limits</button>}
                </>}
                <form onSubmit={(event) => void submit(event)}>
                    {form && <>
                        {text('calls', 'Calls at once', 'A number from 1 to 1000. Once you save limits, this number stays, also when the plan changes.', 'number', 'numeric')}
                        <p className="modal-description">At a limit, calls wait and go out later. Nothing is lost.</p>
                        {text('perMinute', 'Calls per minute', 'From 1 to 10000.', 'number', 'numeric')}
                        {text('perHour', 'Calls per hour', 'From 1 to 100000.', 'number', 'numeric', order.perHour)}
                        {text('perDay', 'Calls per day', 'From 1 to 1000000.', 'number', 'numeric', order.perDay)}
                        {text('minutes', 'Longest call (minutes)', 'From 1 to 240. A shorter limit of the system still applies.', 'number', 'numeric')}
                        {text('spend', 'Monthly spending limit (US dollars)', 'Optional. Empty means no limit.', 'text', 'decimal')}
                        {text('allowed', 'Only these countries', 'Two-letter codes with commas, for example GB, US. Empty means no rule.')}
                        {text('blocked', 'Never these countries', 'Two-letter codes with commas. Empty means no rule.')}
                        {text('prefixes', 'Never numbers starting with', 'With the plus sign and commas, for example +1900. Empty means no rule.')}
                        <div className="form-group">
                            <label><input type="checkbox" checked={form.hoursOn} disabled={sending}
                                onChange={(event) => { const hoursOn = event.target.checked; setForm((now) => now && { ...now, hoursOn }); }} /> Calling hours on</label>
                        </div>
                        {text('from', 'Calls from', '', 'time')}
                        {text('to', 'Calls until', '', 'time')}
                        {text('zone', 'Time zone', 'For example Europe/London. Used when we cannot tell the time zone of the number called.')}
                    </>}
                    {error && <div className="error-banner" role="alert"><p>{error}</p></div>}
                    <div className="modal-actions">
                        <button type="button" className="btn btn-secondary" onClick={onClose} disabled={sending}>Cancel</button>
                        <button type="submit" className="btn btn-primary" disabled={sending || !changed || !valid}>{sending ? 'Saving...' : 'Save call limits'}</button>
                    </div>
                </form>
                <ConfirmationModal
                    isOpen={asking}
                    title="Use standard limits?"
                    message={`The own limits of "${tenant.business_name}" stop. The plan and the standard values apply again.`}
                    confirmLabel="Use standard limits"
                    variant="warning"
                    reason={reason}
                    onReasonChange={setReason}
                    reasonLabel="Reason"
                    reasonPlaceholder="Write a short reason"
                    reasonHelp="Write 3 to 500 characters. We keep this reason in the staff records."
                    reasonAnyNonBlank
                    confirmDisabled={reason.trim().length < 3 || reason.trim().length > 500}
                    onConfirm={() => void applyStandard()}
                    onCancel={() => { if (!pending.current) setAsking(false); }}
                    loading={sending}
                    error={standardError}
                />
            </div>
        </div>
    );
}
