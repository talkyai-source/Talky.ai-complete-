import { useCallback, useEffect, useRef, useState, type FormEvent, type RefObject } from 'react';
import { api } from '../lib/api';
import {
    createAttemptKeys, HELD_LIMIT, listHeldCalls, releaseHeldCall, serverMessage,
    type AttemptKeys, type HeldCall, type ReleaseHoldBody,
} from '../lib/staff-api';
import { useAuthGeneration } from '../lib/use-auth-generation';
import { useDialogFocus } from '../lib/use-dialog-focus';
import { OpsCard, ReadState, Table } from './ops/OpsUi';
import { useOpsRead } from './ops/ops-hooks';
import { when } from './ops/ops-format';
import './StaffDialog.css';

/** The holds staff can decide here, with the proof the server asks for (inbound_campaigns.py). */
const CAUSES: Record<string, { words: string; proof: string; evidence: ReleaseHoldBody['evidence_type'] }> = {
    provider_answer_ambiguous: {
        words: 'We could not tell if the call was answered.', proof: "the phone provider's call record", evidence: 'carrier_cdr',
    },
    usage_exceeded_reservation: {
        words: 'The call used more minutes than were set aside for it.', proof: "the provider's usage record", evidence: 'provider_usage_record',
    },
};
const causeText = (reason: string | null) => (reason && CAUSES[reason]?.words)
    || (reason === 'settlement_switch_disabled' ? 'Billing settlement was switched off.' : 'Another cause.');

function length(seconds: number | null) {
    return seconds === null ? 'Not recorded' : `${Math.floor(seconds / 60)} min ${seconds % 60} s`;
}
const customer = (call: HeldCall) => call.tenant_name || call.tenant_id;

async function fingerprint(file: File) {
    const hash = await crypto.subtle.digest('SHA-256', await file.arrayBuffer());
    return [...new Uint8Array(hash)].map((byte) => byte.toString(16).padStart(2, '0')).join('');
}

function ReleaseDialog({ call, generation, keys, onClose, onReleased, returnFocusFallback }: {
    call: HeldCall;
    generation: number;
    keys: AttemptKeys;
    onClose: () => void;
    onReleased: () => void;
    returnFocusFallback: RefObject<HTMLElement | null>;
}) {
    const root = useRef<HTMLDivElement>(null);
    const mounted = useRef(false), pending = useRef(false);
    const [file, setFile] = useState<File | null>(null);
    const [reference, setReference] = useState('');
    const [reason, setReason] = useState('');
    const [sending, setSending] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const owns = useCallback(() => mounted.current && generation === api.getAuthGeneration(), [generation]);
    useDialogFocus(true, root, onClose, sending, returnFocusFallback);
    useEffect(() => {
        mounted.current = true;
        return () => { mounted.current = false; };
    }, []);

    const cause = CAUSES[call.hold_reason ?? ''];
    const ready = Boolean(file) && reference.trim().length >= 3 && reason.trim().length >= 8;

    const submit = async (event: FormEvent) => {
        event.preventDefault();
        if (!ready || !file || !cause || !call.hold_reason || pending.current) return;
        pending.current = true;
        setSending(true);
        setError(null);
        let digest: string;
        try { digest = await fingerprint(file); }
        catch {
            if (!owns()) return;
            pending.current = false;
            setSending(false);
            setError('The file could not be read. Pick it again.');
            return;
        }
        if (!owns()) return;
        const body: ReleaseHoldBody = {
            hold_reason: call.hold_reason, decision: 'release_unanswered', evidence_type: cause.evidence,
            evidence_reference: reference.trim(), evidence_sha256: digest, adjudication_reason: reason.trim(),
        };
        const attempt = `${call.call_id}:${JSON.stringify(body)}`;
        const res = await releaseHeldCall(call.tenant_id, call.call_id, body, keys.keyFor(attempt));
        keys.answered(attempt, res.error);
        if (!owns()) return;
        pending.current = false;
        setSending(false);
        if (res.error || res.data?.call_id !== call.call_id || res.data.billing_status !== 'released') {
            setError(!res.error ? 'The server did not confirm this. Refresh the list to check.'
                : res.error.status === 409 ? 'This call cannot be released: it has not ended yet, or the hold was already decided. Close this and refresh the list.'
                    : serverMessage(res.error));
            return;
        }
        onReleased();
    };

    return (
        <div className="modal-overlay" onClick={() => { if (!sending) onClose(); }}>
            <div className="modal-content staff-dialog" role="dialog" aria-modal="true" aria-labelledby="release-title" ref={root} tabIndex={-1} onClick={(event) => event.stopPropagation()}>
                <h3 id="release-title" className="modal-title">Release without charge - {customer(call)}</h3>
                <p className="modal-description">
                    Call of {when(call.created_at)}, {length(call.duration_seconds)}. {causeText(call.hold_reason)} The customer
                    is not charged for this call. Use this only when {cause?.proof} shows there is nothing to charge.
                    To charge for a call, ask an engineer.
                </p>
                <form onSubmit={(event) => void submit(event)}>
                    <div className="form-group">
                        <label htmlFor="release-file">Proof file ({cause?.proof})</label>
                        <input id="release-file" type="file" disabled={sending} onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
                        <span className="form-help">The file is not uploaded or stored. We save only a code made from it, so keep the file.</span>
                    </div>
                    <div className="form-group">
                        <label htmlFor="release-reference">Provider&apos;s reference for this call</label>
                        <input id="release-reference" className="form-input" maxLength={255} value={reference} disabled={sending}
                            onChange={(event) => setReference(event.target.value)} />
                        <span className="form-help">At least 3 characters.</span>
                    </div>
                    <div className="form-group">
                        <label htmlFor="release-reason">Reason</label>
                        <textarea id="release-reason" className="form-input" rows={3} maxLength={1000} value={reason} disabled={sending}
                            onChange={(event) => setReason(event.target.value)} />
                        <span className="form-help">At least 8 characters. We keep this reason in the staff records.</span>
                    </div>
                    {error && <div className="error-banner" role="alert"><p>{error}</p></div>}
                    <div className="modal-actions">
                        <button type="button" className="btn btn-secondary" onClick={onClose} disabled={sending}>Cancel</button>
                        <button type="submit" className="btn btn-primary" disabled={sending || !ready}>{sending ? 'Sending...' : 'Release without charge'}</button>
                    </div>
                </form>
            </div>
        </div>
    );
}

function OwnedHeldMinutes({ generation }: { generation: number }) {
    const read = useOpsRead(listHeldCalls);
    const [keys] = useState(createAttemptKeys);
    const [chosen, setChosen] = useState<HeldCall | null>(null);
    const [saved, setSaved] = useState<string | null>(null);
    const heading = useRef<HTMLButtonElement>(null);

    return (
        <>
            {saved && <div className="success-banner" role="status">{saved}</div>}
            <OpsCard title="Held minutes" actions={<button type="button" ref={heading} className="btn btn-secondary btn-sm"
                disabled={read.loading} onClick={read.reload}>Refresh held minutes</button>}>
                <p className="section-help">
                    Incoming calls whose minutes wait for a decision. You can release a call without charge here.
                    Charging for a call needs an engineer.
                </p>
                <ReadState read={read} what="the held minutes" empty={(data) => data.items.length === 0} emptyText="No minutes are held.">
                    {(data) => <>
                        {data.items.length === HELD_LIMIT && <p>Only the oldest {HELD_LIMIT} calls are shown.</p>}
                        <Table label="Held minutes" head={['Customer', 'Date', 'Length', 'Cause', 'Action']}>
                            {data.items.map((call) => <tr key={call.call_id}>
                                <td>{customer(call)}</td>
                                <td>{when(call.created_at)}</td>
                                <td>{length(call.duration_seconds)}</td>
                                <td>{causeText(call.hold_reason)}</td>
                                <td>{CAUSES[call.hold_reason ?? '']
                                    ? <button type="button" className="btn btn-secondary" aria-label={`Release without charge: ${customer(call)}, ${when(call.created_at)}`}
                                        onClick={() => { setSaved(null); setChosen(call); }}>Release without charge</button>
                                    : 'An engineer must decide.'}</td>
                            </tr>)}
                        </Table>
                    </>}
                </ReadState>
            </OpsCard>
            {chosen && <ReleaseDialog call={chosen} generation={generation} keys={keys} returnFocusFallback={heading}
                onClose={() => { setChosen(null); read.reload(); }}
                onReleased={() => { setSaved(`Released without charge: ${customer(chosen)}, ${when(chosen.created_at)}.`); setChosen(null); read.reload(); }} />}
        </>
    );
}

/** Staff release held minutes: GET /admin/billing-holds and the inbound resolve route. */
export function HeldMinutesCard() {
    const generation = useAuthGeneration();
    return <OwnedHeldMinutes key={generation} generation={generation} />;
}
