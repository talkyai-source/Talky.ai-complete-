import { useState, type FormEvent } from 'react';
import { AlertCircle, KeyRound } from 'lucide-react';
import { api } from '../lib/api';
import type { TwoStepStart } from '../lib/auth';
import './TwoStepSetup.css';

/** First staff sign-in: turn on the second step. The session behind it can do nothing else here and ends afterwards. */
export function TwoStepSetup({ start, onEnd }: { start: TwoStepStart; onEnd: (result: 'on' | 'cancelled' | 'unknown') => void }) {
    const [code, setCode] = useState('');
    const [sending, setSending] = useState(false);
    const [error, setError] = useState<string | null>(null);
    const [recovery, setRecovery] = useState<string[] | null>(null);
    const [savedCodes, setSavedCodes] = useState(false);
    const [copied, setCopied] = useState('');

    const confirm = async (event: FormEvent) => {
        event.preventDefault();
        if (sending) return;
        if (!/^\d{6}$/.test(code.trim())) { setError('Enter the six digits that the app shows.'); return; }
        setSending(true); setError(null);
        const result = await api.confirmTwoStep(code.trim());
        setSending(false); setCode('');
        if (Array.isArray(result.data?.recovery_codes) && result.data.recovery_codes.length > 0) { setRecovery(result.data.recovery_codes); return; }
        // Without a clear answer it may already be on: only a new sign-in shows which.
        if (!result.error?.status || result.error.status >= 500 || result.error.code === 'INVALID_RESPONSE') onEnd('unknown');
        else setError(result.error.message);
    };
    const copy = async () => {
        try { await navigator.clipboard.writeText((recovery ?? []).join('\n')); setCopied('Copied.'); }
        catch { setCopied('Copying is not possible here. Write the codes down.'); }
    };

    if (recovery) return <div className="login-form">
        <p><strong>Save these recovery codes now.</strong> Each one works once if you lose your phone. They are not shown again.</p>
        <ul className="two-step-codes" aria-label="Recovery codes">{recovery.map((item) => <li key={item}><code>{item}</code></li>)}</ul>
        <button type="button" className="btn btn-secondary" onClick={() => void copy()}>Copy the codes</button>
        {copied && <p role="status">{copied}</p>}
        <label><input type="checkbox" checked={savedCodes} onChange={(event) => setSavedCodes(event.target.checked)} /> I saved the codes in a safe place</label>
        <button type="button" className="login-button" disabled={!savedCodes} onClick={() => onEnd('on')}>Continue to sign in</button>
    </div>;

    return <form onSubmit={(event) => void confirm(event)} className="login-form" aria-busy={sending}>
        <p>1. Open an authenticator app on your phone, for example Google Authenticator, and scan this picture.</p>
        {start.picture && <img className="two-step-picture" src={start.picture} alt="QR code for your authenticator app" width={200} height={200} />}
        <details open={!start.picture}><summary>I cannot scan it</summary>
            <p>Type this key into the app instead:</p><p><code className="two-step-key">{start.key}</code></p>
        </details>
        {error && <div className="login-error" role="alert"><AlertCircle size={16} /><span>{error}</span></div>}
        <div className="form-group">
            <label htmlFor="two-step-code">2. Type the 6-digit code that the app shows</label>
            <div className="input-wrapper"><KeyRound size={18} /><input id="two-step-code" type="text" value={code} inputMode="numeric"
                autoComplete="one-time-code" maxLength={6} required disabled={sending} placeholder="000000"
                onChange={(event) => setCode(event.target.value)} /></div>
        </div>
        <button type="submit" className="login-button" disabled={sending}>{sending ? 'Checking...' : 'Turn on two-step sign-in'}</button>
        <button type="button" className="btn btn-secondary" disabled={sending} onClick={() => onEnd('cancelled')}>Cancel</button>
    </form>;
}
