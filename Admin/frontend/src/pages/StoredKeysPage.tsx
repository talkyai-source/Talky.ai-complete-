import { useCallback, useState, type FormEvent } from 'react';
import { KeyRound } from 'lucide-react';
import { TenantFilter } from '../components/TenantFilter';
import { ConfirmDialog, Field, OneTimeValue, OpsCard, OpsPage, ReadState, Saved, Table } from '../components/ops/OpsUi';
import { useConfirmedAction, useOpsRead, type ConfirmedAction } from '../components/ops/ops-hooks';
import { when, words } from '../components/ops/ops-format';
import { compromiseKey, createKey, expiringKeys, listKeys, replaceKey, revokeKey, type StoredKey } from '../lib/ops-api';

const TYPES: Record<string, string> = {
    TENANT_API_KEY: 'API key (made by the system)', WEBHOOK_HMAC: 'Webhook signing key',
    INTEGRATION_OAUTH: 'Connected service token', EMERGENCY_BREAK_GLASS: 'Emergency key', PLATFORM: 'Platform key',
};
const kind = (value: string) => TYPES[value] ?? words(value);
const WARNING = 'Copy it now and keep it somewhere safe. It cannot be shown again.';

export function StoredKeysPage() {
    return (
        <OpsPage icon={<KeyRound />} title="Stored keys" description="Keys and passwords the system keeps. Their values are never shown.">
            <Content />
        </OpsPage>
    );
}

function Content() {
    const [place, setPlace] = useState<'platform' | 'workspace'>('platform');
    const [tenant, setTenant] = useState('');
    const scope = place === 'platform' ? '' : tenant;
    const ready = place === 'platform' || tenant !== '';
    return (
        <>
            <p className="info-banner">This is a safe place for keys. Changing a key here does not change the key a service already uses: change it there as well.</p>
            <OpsCard title="Whose keys">
                <div className="ops-toolbar">
                    <Field label="Show keys for">
                        <select className="filter-select" value={place} onChange={(event) => setPlace(event.target.value as 'platform' | 'workspace')}>
                            <option value="platform">The platform</option>
                            <option value="workspace">One workspace</option>
                        </select>
                    </Field>
                    {place === 'workspace' && <TenantFilter includeArchived value={tenant} onChange={setTenant}
                        label="Workspace" searchLabel="Find a workspace" emptyLabel="Choose a workspace" />}
                </div>
            </OpsCard>
            {ready ? <Keys key={scope || 'platform'} tenant={scope} /> : <div className="empty-state"><p>Choose a workspace to see its keys.</p></div>}
            <Expiring />
        </>
    );
}

function Expiring() {
    const [days, setDays] = useState(30);
    const load = useCallback(() => expiringKeys(days), [days]);
    const read = useOpsRead(load);
    return (
        <OpsCard title="Expiring soon" actions={
            <select className="filter-select" aria-label="Expiring within" value={days} onChange={(event) => setDays(Number(event.target.value))}>
                <option value={7}>Within 7 days</option><option value={30}>Within 30 days</option><option value={90}>Within 90 days</option>
            </select>
        }>
            <ReadState read={read} what="the expiring keys" empty={(data) => data.secrets.length === 0} emptyText="No key expires in this period.">
                {(data) => (
                    <Table label="Expiring keys" head={['Name', 'Type', 'Belongs to', 'Expires']}>
                        {data.secrets.map((row) => (
                            <tr key={row.secret_id}>
                                <td>{row.secret_name}</td><td>{kind(row.secret_type)}</td>
                                <td>{row.tenant_id ?? 'The platform'}</td><td>{when(row.expires_at)}</td>
                            </tr>
                        ))}
                    </Table>
                )}
            </ReadState>
        </OpsCard>
    );
}

function Keys({ tenant }: { tenant: string }) {
    const [old, setOld] = useState(false);
    const load = useCallback(() => listKeys(tenant, old), [tenant, old]);
    const read = useOpsRead(load);
    const action = useConfirmedAction();
    const [replacing, setReplacing] = useState<StoredKey | null>(null);
    const [shown, setShown] = useState<string | null>(null);

    const stop = (row: StoredKey, compromised: boolean) => action.open({
        title: compromised ? 'Mark this key as stolen or leaked?' : 'Revoke this key?',
        message: row.secret_type === 'TENANT_API_KEY' ? `"${row.secret_name}" stops working at once. Anything that uses it will fail. This cannot be undone.`
            : `"${row.secret_name}" is marked as no longer valid here. This cannot be undone. A service that already uses the key keeps using it until you change it there.`,
        confirmLabel: compromised ? 'Mark as compromised' : 'Revoke key', variant: 'danger',
        reasonLabel: compromised ? 'What happened?' : 'Why is it revoked?',
        run: (reason) => (compromised ? compromiseKey : revokeKey)(tenant, row.secret_id, reason),
        done: () => { setReplacing(null); read.reload(); },
    });

    return (
        <>
            <Saved action={action} />
            {shown && <OneTimeValue label="New key" value={shown} warning={WARNING} onDone={() => setShown(null)} />}
            <OpsCard title="Keys" note={read.data ? `${read.data.secrets.length} shown` : undefined}
                actions={tenant ? <label className="ops-field ops-check"><input type="checkbox" checked={old} onChange={(event) => setOld(event.target.checked)} />Show revoked and old</label> : undefined}>
                <ReadState read={read} what="the keys" empty={(data) => data.secrets.length === 0} emptyText="No keys are stored here.">
                    {(data) => (
                        <Table label="Stored keys" head={['Name', 'Type', 'Version', 'State', 'Created', 'Expires', 'Last used', 'Actions']}>
                            {data.secrets.map((row) => {
                                const stopped = row.status === 'revoked' || row.status === 'compromised';
                                return (
                                    <tr key={row.secret_id}>
                                        <td>{row.secret_name}{row.description && <div className="ops-muted">{row.description}</div>}</td>
                                        <td>{kind(row.secret_type)}</td>
                                        <td>{row.version}</td>
                                        <td>{row.status === 'rotated' ? 'Replaced, still working' : words(row.status)}</td>
                                        <td>{when(row.created_at)}</td>
                                        <td>{row.expires_at ? when(row.expires_at) : 'Never'}</td>
                                        <td>{when(row.last_accessed_at)}</td>
                                        <td><div className="ops-actions">
                                            {!stopped && !row.rotated_to && <button className="btn btn-secondary" onClick={() => setReplacing(row)}>Replace</button>}
                                            {tenant && !stopped && <button className="btn btn-danger" onClick={() => stop(row, false)}>Revoke</button>}
                                            {tenant && row.status !== 'compromised' && <button className="btn btn-danger" onClick={() => stop(row, true)}>Compromised</button>}
                                        </div></td>
                                    </tr>
                                );
                            })}
                        </Table>
                    )}
                </ReadState>
                {!tenant && <p className="ops-muted">The server has no way to revoke a platform key here. Replace it instead.</p>}
            </OpsCard>
            {replacing && <ReplaceForm key={replacing.secret_id} row={replacing} tenant={tenant} action={action} show={setShown}
                close={() => setReplacing(null)} reload={read.reload} />}
            <CreateForm tenant={tenant} action={action} show={setShown} reload={read.reload} />
            <ConfirmDialog action={action} />
        </>
    );
}

function SecretInput({ label, value, set }: { label: string; value: string; set: (value: string) => void }) {
    return (
        <Field label={label}>
            <input className="form-input" name="secret_value" type="password" autoComplete="new-password" value={value} onChange={(event) => set(event.target.value)} />
        </Field>
    );
}

function ReplaceForm({ row, tenant, action, show, close, reload }: {
    row: StoredKey; tenant: string; action: ConfirmedAction; show: (key: string) => void; close: () => void; reload: () => void;
}) {
    const made = row.secret_type === 'TENANT_API_KEY';
    const [value, setValue] = useState('');
    const [hours, setHours] = useState('24');
    const submit = (event: FormEvent) => {
        event.preventDefault();
        const grace = Number(hours);
        let key: string | undefined;
        action.open({
            title: 'Replace this key?',
            message: !made ? `The new value of "${row.secret_name}" is saved here. A service that already uses the old one keeps using it until you change it there.`
                : grace > 0 ? `The old "${row.secret_name}" keeps working for ${grace} hour(s), then stops.` : `The old "${row.secret_name}" stops working at once.`,
            confirmLabel: 'Replace key', once: true,
            run: async () => {
                const sent = value;
                setValue('');
                const result = await replaceKey(tenant, row.secret_id, { grace_period_hours: grace, ...(made ? {} : { value: { value: sent } }) });
                key = result.data?.api_key;
                return result;
            },
            done: () => { if (key) show(key); close(); reload(); },
            failed: (error) => { if (error.status === 409) { close(); reload(); } },
        });
    };
    return (
        <OpsCard title={`Replace ${row.secret_name}`}>
            <form className="ops-form" onSubmit={submit}>
                {made ? <p>The system makes the new key and shows it once.</p> : <SecretInput label="New value" value={value} set={setValue} />}
                <Field label="Old key keeps working for (hours)">
                    <input className="form-input" type="number" name="grace" min={0} max={720} step={1} required value={hours} onChange={(event) => setHours(event.target.value)} />
                </Field>
                <div className="ops-actions ops-wide">
                    <button type="submit" className="btn btn-primary" disabled={(!made && !value) || hours === ''}>Replace</button>
                    <button type="button" className="btn btn-secondary" onClick={close}>Cancel</button>
                </div>
            </form>
        </OpsCard>
    );
}

function CreateForm({ tenant, action, show, reload }: { tenant: string; action: ConfirmedAction; show: (key: string) => void; reload: () => void }) {
    const types = tenant ? ['TENANT_API_KEY', 'WEBHOOK_HMAC', 'INTEGRATION_OAUTH', 'EMERGENCY_BREAK_GLASS'] : ['PLATFORM'];
    const [name, setName] = useState('');
    const [type, setType] = useState(types[0]);
    const [description, setDescription] = useState('');
    const [value, setValue] = useState('');
    const [days, setDays] = useState('90');
    const [test, setTest] = useState(false);
    const made = type === 'TENANT_API_KEY';
    const submit = (event: FormEvent) => {
        event.preventDefault();
        let key: string | null | undefined;
        action.open({
            title: 'Create this key?', message: `"${name.trim()}" will be stored ${tenant ? 'for the chosen workspace' : 'for the platform'}.`,
            confirmLabel: 'Create key', once: true,
            run: async () => {
                const sent = value;
                setValue('');
                const result = await createKey(tenant, {
                    secret_name: name.trim(), secret_type: type, description: description.trim() || undefined,
                    value: made ? {} : { value: sent }, rotation_days: Number(days), test_key: made && test,
                });
                key = result.data?.api_key;
                return result;
            },
            done: () => { if (key) show(key); setName(''); setDescription(''); reload(); },
        });
    };
    return (
        <OpsCard title="Create a key">
            <form className="ops-form" onSubmit={submit}>
                <Field label="Name"><input className="form-input" name="secret_name" required autoComplete="off" value={name} onChange={(event) => setName(event.target.value)} /></Field>
                <Field label="Type">
                    <select className="filter-select" value={type} onChange={(event) => { setType(event.target.value); setValue(''); }}>
                        {types.map((item) => <option key={item} value={item}>{kind(item)}</option>)}
                    </select>
                </Field>
                <Field label="Description (optional)"><input className="form-input" value={description} onChange={(event) => setDescription(event.target.value)} /></Field>
                {!made && <SecretInput label="Value" value={value} set={setValue} />}
                <Field label="Expires after (days)" help="0 means it never expires.">
                    <input className="form-input" type="number" min={0} step={1} required value={days} onChange={(event) => setDays(event.target.value)} />
                </Field>
                {made && <label className="ops-field ops-check"><input type="checkbox" checked={test} onChange={(event) => setTest(event.target.checked)} />Test key</label>}
                <div className="ops-wide"><button type="submit" className="btn btn-primary" disabled={!name.trim() || (!made && !value) || days === ''}>Create key</button></div>
            </form>
        </OpsCard>
    );
}
