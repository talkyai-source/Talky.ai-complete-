import { useCallback, useEffect, useRef, useState, type FormEvent, type RefObject } from 'react';
import { api, type TenantListItem, type TenantMutationReceipt } from '../lib/api';
import { changeTenantPlan, getStaffPlans, serverMessage, type StaffPlan } from '../lib/staff-api';
import { formatMinorAmount } from '../lib/money-format';
import { useDialogFocus } from '../lib/use-dialog-focus';
import './StaffDialog.css';

function planFacts(plan: StaffPlan) {
    const price = `${formatMinorAmount(Math.round(plan.price * 100), 'USD', 2)}${plan.billing_period ? ` ${plan.billing_period}` : ''}`;
    const minutes = plan.billing_model === 'prepaid' ? 'Pay as you go minutes' : `${plan.minutes} minutes`;
    return [price, minutes, `Agents: ${plan.agents ?? 'not set'}`, `Calls at once: ${plan.concurrent_calls ?? 'not set'}`].join(' · ');
}

/** Staff give one workspace another plan: POST /admin/tenants/{id}/plan. */
export function PlanChangeDialog({ tenant, generation, onClose, onSaved, onStale, returnFocusFallback }: {
    tenant: TenantListItem;
    generation: number;
    onClose: () => void;
    onSaved: (receipt: TenantMutationReceipt) => void;
    onStale: () => void;
    returnFocusFallback?: RefObject<HTMLElement | null>;
}) {
    const root = useRef<HTMLDivElement>(null);
    const mounted = useRef(false), pending = useRef(false);
    const [plans, setPlans] = useState<StaffPlan[] | null>(null);
    const [loadError, setLoadError] = useState<string | null>(null);
    const [planId, setPlanId] = useState('');
    const [reason, setReason] = useState('');
    const [sending, setSending] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const owns = useCallback(() => mounted.current && generation === api.getAuthGeneration(), [generation]);
    useDialogFocus(true, root, onClose, sending, returnFocusFallback);

    const [attempt, setAttempt] = useState(0);
    useEffect(() => {
        mounted.current = true;
        return () => { mounted.current = false; };
    }, []);
    useEffect(() => {
        void getStaffPlans().then((res) => {
            if (!owns()) return;
            if (res.error || !Array.isArray(res.data?.items)) {
                setLoadError(res.error ? serverMessage(res.error) : 'The list of plans is incomplete.');
                return;
            }
            setLoadError(null);
            setPlans(res.data.items);
        });
    }, [owns, attempt]);

    const length = reason.trim().length;
    const ready = Boolean(planId) && planId !== tenant.plan_id && length >= 3 && length <= 500 && tenant.updated_at !== undefined;

    const submit = async (event: FormEvent) => {
        event.preventDefault();
        if (!ready || pending.current) return;
        pending.current = true;
        setSending(true);
        setError(null);
        const res = await changeTenantPlan(tenant.id, { plan_id: planId, reason: reason.trim(), expected_updated_at: tenant.updated_at ?? null });
        if (!owns()) return;
        pending.current = false;
        setSending(false);
        if (res.error || res.data?.id !== tenant.id) {
            setError(res.error ? serverMessage(res.error) : 'The server did not confirm this. Refresh the list to check.');
            if (res.error?.code === 'TENANT_CHANGED') onStale();
            return;
        }
        onSaved(res.data);
    };

    return (
        <div className="modal-overlay" onClick={() => { if (!sending) onClose(); }}>
            <div className="modal-content staff-dialog" role="dialog" aria-modal="true" aria-labelledby="plan-change-title" ref={root} tabIndex={-1} onClick={(event) => event.stopPropagation()}>
                <h3 id="plan-change-title" className="modal-title">Change plan - {tenant.business_name}</h3>
                <p className="modal-description">
                    Current plan: {tenant.plan_name || tenant.plan_id || 'No Plan'}. This does not charge or refund the customer.
                    A new month with the new plan&apos;s minutes starts now. Bought minutes stay.
                </p>
                {tenant.updated_at === undefined && <p role="alert">The tenant version is missing. Close this dialog and refresh the list.</p>}
                <form onSubmit={(event) => void submit(event)}>
                    {loadError ? <div className="error-banner" role="alert">
                        <p>{loadError}</p>
                        <button type="button" onClick={() => setAttempt((before) => before + 1)}>Retry</button>
                    </div> : !plans ? <p role="status">Loading plans…</p> : <fieldset className="staff-dialog-plans" disabled={sending}>
                        <legend>New plan</legend>
                        {plans.map((plan) => <label key={plan.id}>
                            <input type="radio" name="plan" value={plan.id} checked={planId === plan.id}
                                disabled={plan.id === tenant.plan_id} onChange={() => setPlanId(plan.id)} />
                            <span>{plan.name}{plan.id === tenant.plan_id ? ' (current plan)' : ''}<small>{planFacts(plan)}</small></span>
                        </label>)}
                    </fieldset>}
                    <div className="form-group">
                        <label htmlFor="plan-change-reason">Reason</label>
                        <textarea id="plan-change-reason" className="form-input" rows={3} maxLength={500} value={reason}
                            disabled={sending} onChange={(event) => setReason(event.target.value)} />
                        <span className="form-help">Write 3 to 500 characters. We keep this reason in the staff records.</span>
                    </div>
                    {error && <div className="error-banner" role="alert"><p>{error}</p></div>}
                    <div className="modal-actions">
                        <button type="button" className="btn btn-secondary" onClick={onClose} disabled={sending}>Cancel</button>
                        <button type="submit" className="btn btn-primary" disabled={sending || !ready}>{sending ? 'Saving...' : 'Save new plan'}</button>
                    </div>
                </form>
            </div>
        </div>
    );
}
