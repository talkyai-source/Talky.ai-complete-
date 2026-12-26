import { useRef, useState, type FormEvent } from 'react';
import { api } from '../lib/api';
import { isLicenseSearch, type LicenseMatch } from '../lib/appsumo-review';
import { useAuthGeneration } from '../lib/use-auth-generation';
import { useOperationOwner } from '../lib/use-operation-owner';

const states = {
    inactive: 'Purchased, not active in AppSumo yet',
    active: 'Active',
    deactivated: 'Ended',
};

/** Exact match only. The key goes in the request body and leaves the page once the search is sent. */
export function AppSumoLicenseSearch({ onOpen }: { onOpen: (tenantId: string) => void }) {
    const generation = useAuthGeneration();
    const [attempt, setAttempt] = useState(0);
    const capture = useOperationOwner(generation, String(attempt));
    const field = useRef<HTMLInputElement>(null);
    const [busy, setBusy] = useState(false);
    const [problem, setProblem] = useState('');
    const [result, setResult] = useState<{ match: LicenseMatch | null } | null>(null);

    async function search(event: FormEvent) {
        event.preventDefault();
        const value = field.current?.value.trim() ?? '';
        if (busy || !value) return;
        const owns = capture();
        if (field.current) field.current.value = '';
        setBusy(true);
        setProblem('');
        setResult(null);
        const reply = await api.searchAppSumoLicense(value).catch(() => null);
        if (!owns()) return;
        setBusy(false);
        setAttempt(attempt + 1);
        if (reply && !reply.error && isLicenseSearch(reply.data)) setResult({ match: reply.data.match });
        else setProblem(reply?.error?.status === 422
            ? 'Enter the full license key or code.'
            : 'The search could not be completed. Try again before you answer the buyer.');
    }

    const match = result?.match;
    return <div className="as-search">
        <form className="as-search-form" autoComplete="off" onSubmit={(event) => void search(event)}>
            <label htmlFor="license-search">Find by license key or code</label>
            <input id="license-search" ref={field} className="form-input" type="text" maxLength={64} required
                autoComplete="off" spellCheck={false} aria-describedby="license-search-help" disabled={busy} />
            <button type="submit" className="btn btn-secondary btn-sm" disabled={busy}>{busy ? 'Searching…' : 'Find license'}</button>
        </form>
        <p id="license-search-help" className="as-search-help">Each search is recorded with your account.</p>
        {problem && <p role="alert">{problem}</p>}
        {result && <div role="status" className="as-search-result">
            {!match ? <p>No license matches this key or code. Check it with the buyer.</p> : <>
                <p><strong>Tier {match.tier} · {match.partner_plan_name}</strong> · {match.refunded ? 'Refunded' : states[match.state]}</p>
                {match.replaced && <p>This key was replaced by a newer one after a tier change.</p>}
                {match.tenant_id && match.workspace
                    ? <p>Linked to <strong>{match.workspace}</strong>. <button type="button" className="btn btn-secondary btn-sm"
                        onClick={() => { if (match.tenant_id) onOpen(match.tenant_id); }}>Open license record</button></p>
                    : <p>{match.state === 'deactivated' ? 'It was never linked to a workspace.' : 'Not linked to a workspace yet. The buyer still needs to activate it.'}</p>}
            </>}
        </div>}
    </div>;
}
