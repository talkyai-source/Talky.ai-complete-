import { useEffect, useRef, useState, type FormEvent, type RefObject } from 'react';
import { api } from '../lib/api';
import { addCustomerLine, serverMessage, switchCustomerLine, type AttemptKeys, type CustomerLineRequest } from '../lib/staff-api';
import { useDialogFocus } from '../lib/use-dialog-focus';
import { TenantFilter } from './TenantFilter';
import './StaffDialog.css';

/** Add a phone line to one workspace, and switch it on if asked. */
export function AddLineForm({ generation, keys, onClose, onAdded, returnFocusFallback }: {
    generation: number;
    keys: AttemptKeys;
    onClose: () => void;
    onAdded: (result: { text: string; problem: boolean }) => void;
    returnFocusFallback?: RefObject<HTMLElement | null>;
}) {
    const root = useRef<HTMLDivElement>(null);
    const mounted = useRef(false), pending = useRef(false);
    const [workspace, setWorkspace] = useState('');
    const [name, setName] = useState('');
    const [address, setAddress] = useState('');
    const [port, setPort] = useState('5060');
    const [transport, setTransport] = useState<CustomerLineRequest['transport']>('udp');
    const [direction, setDirection] = useState<CustomerLineRequest['direction']>('both');
    const [username, setUsername] = useState('');
    const [password, setPassword] = useState('');
    const [switchOn, setSwitchOn] = useState(true);
    const [sending, setSending] = useState(false);
    const [error, setError] = useState<string | null>(null);
    useDialogFocus(true, root, onClose, sending, returnFocusFallback);
    useEffect(() => { mounted.current = true; return () => { mounted.current = false; }; }, []);

    const portNumber = /^\d+$/.test(port.trim()) ? Number(port) : 0;
    const halfSignIn = Boolean(username) !== Boolean(password);
    const ready = Boolean(workspace) && name.trim().length >= 3 && address.trim().length >= 3
        && portNumber >= 1 && portNumber <= 65535 && !halfSignIn;

    const submit = async (event: FormEvent) => {
        event.preventDefault();
        if (!ready || pending.current) return;
        const line: CustomerLineRequest = { trunk_name: name.trim(), sip_domain: address.trim(), port: portNumber, transport, direction };
        // The password is left out of what identifies the attempt, so it is not held anywhere after sending.
        const attempt = JSON.stringify([workspace, line, username]);
        // With sign-in details the line registers with the provider, as in the customer's own form.
        const body = username ? { ...line, auth_username: username, auth_password: password, metadata: { register: true } } : line;
        const owns = () => mounted.current && generation === api.getAuthGeneration();
        pending.current = true;
        setSending(true);
        setError(null);
        const request = addCustomerLine(workspace, body, keys.keyFor(attempt));
        setPassword('');
        const res = await request;
        keys.answered(attempt, res.error);
        if (!owns()) return;
        if (res.error || !res.data?.id) {
            pending.current = false;
            setSending(false);
            setError(res.error ? serverMessage(res.error) : 'The server did not confirm this. Check the list before trying again.');
            return;
        }
        const added = `The line "${line.trunk_name}" was added`;
        if (!switchOn) {
            onAdded({ text: `${added}. It is switched off.`, problem: false });
            return;
        }
        const activation = `${res.data.id}:true`;
        const on = await switchCustomerLine(res.data.id, true, 'New line set up by staff', keys.keyFor(activation));
        keys.answered(activation, on.error);
        if (!owns()) return;
        onAdded(on.error || !on.data?.is_active
            ? { text: `${added}, but switching it on was not confirmed. ${on.error ? serverMessage(on.error) : ''} Check the list and use Switch on.`, problem: true }
            : { text: `${added} and switched on.`, problem: false });
    };

    const field = (id: string, label: string, value: string, set: (value: string) => void, extra: object = {}) => (
        <div className="form-group">
            <label htmlFor={id}>{label}</label>
            <input id={id} className="form-input" value={value} disabled={sending} onChange={(event) => set(event.target.value)} {...extra} />
        </div>
    );

    return (
        <div className="modal-overlay" onClick={() => { if (!sending) onClose(); }}>
            <div className="modal-content staff-dialog" role="dialog" aria-modal="true" aria-labelledby="add-line-title" ref={root} tabIndex={-1} onClick={(event) => event.stopPropagation()}>
                <h3 id="add-line-title" className="modal-title">Add a phone line</h3>
                <form onSubmit={(event) => void submit(event)} autoComplete="off">
                    {/* Enter in the workspace search must not send the form. */}
                    <div className="form-group" onKeyDown={(event) => { if (event.key === 'Enter' && event.target instanceof HTMLInputElement) event.preventDefault(); }}>
                        <TenantFilter value={workspace} onChange={setWorkspace} disabled={sending}
                            label="Workspace" searchLabel="Search workspaces" emptyLabel="Choose a workspace" />
                    </div>
                    {field('line-name', 'Line name', name, setName, { minLength: 3, maxLength: 100 })}
                    {field('line-address', 'SIP address', address, setAddress, { maxLength: 255, placeholder: 'sip.provider.com' })}
                    {field('line-port', 'Port', port, setPort, { inputMode: 'numeric' })}
                    <div className="form-group">
                        <label htmlFor="line-transport">Transport</label>
                        <select id="line-transport" className="form-input" value={transport} disabled={sending}
                            onChange={(event) => setTransport(event.target.value as CustomerLineRequest['transport'])}>
                            <option value="udp">UDP</option>
                            <option value="tcp">TCP</option>
                            <option value="tls">TLS</option>
                        </select>
                    </div>
                    <div className="form-group">
                        <label htmlFor="line-direction">Direction</label>
                        <select id="line-direction" className="form-input" value={direction} disabled={sending}
                            onChange={(event) => setDirection(event.target.value as CustomerLineRequest['direction'])}>
                            <option value="both">Calls in and out</option>
                            <option value="outbound">Calls out only</option>
                            <option value="inbound">Calls in only</option>
                        </select>
                    </div>
                    {field('line-username', 'User name', username, setUsername, { maxLength: 255, autoComplete: 'off' })}
                    {field('line-password', 'Password', password, setPassword, { type: 'password', maxLength: 255, autoComplete: 'new-password' })}
                    <p className="form-help">Fill in both the user name and the password, or leave both empty.</p>
                    <label>
                        <input type="checkbox" checked={switchOn} disabled={sending} onChange={(event) => setSwitchOn(event.target.checked)} /> Switch on now
                    </label>
                    {error && <div className="error-banner" role="alert"><p>{error}</p></div>}
                    <div className="modal-actions">
                        <button type="button" className="btn btn-secondary" onClick={onClose} disabled={sending}>Cancel</button>
                        <button type="submit" className="btn btn-primary" disabled={sending || !ready}>{sending ? 'Adding...' : 'Add line'}</button>
                    </div>
                </form>
            </div>
        </div>
    );
}
