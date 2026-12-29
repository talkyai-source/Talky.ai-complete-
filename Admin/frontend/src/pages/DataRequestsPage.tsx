import { useState, type FormEvent } from 'react';
import { UserSearch } from 'lucide-react';
import { TenantFilter } from '../components/TenantFilter';
import { ConfirmDialog, Facts, Field, OpsCard, OpsPage, Saved, Table } from '../components/ops/OpsUi';
import { useConfirmedAction } from '../components/ops/ops-hooks';
import { saveFile, words } from '../components/ops/ops-format';
import { useOperationOwner } from '../lib/use-operation-owner';
import { useAuthGeneration } from '../lib/use-auth-generation';
import { serverMessage } from '../lib/staff-api';
import { exportDsar, previewDsar, type DsarManifest, type DsarScope } from '../lib/ops-api';

type Kind = 'phone' | 'email' | 'whole_tenant';

export function DataRequestsPage() {
    return (
        <OpsPage icon={<UserSearch />} title="Data requests" description="See what is stored about a person and give them a copy.">
            <Content />
        </OpsPage>
    );
}

function Content() {
    const [tenant, setTenant] = useState('');
    const [kind, setKind] = useState<Kind>('phone');
    const [value, setValue] = useState('');
    const key = JSON.stringify([tenant, kind, value.trim()]);
    const capture = useOperationOwner(useAuthGeneration(), key);
    const [busy, setBusy] = useState(false);
    // An answer is shown only while the question on screen is the one that was asked.
    const [answer, setAnswer] = useState<{ key: string; scope: DsarScope; manifest?: DsarManifest; error?: string } | null>(null);
    const current = answer?.key === key ? answer : null;
    const action = useConfirmedAction();

    const preview = async (event: FormEvent) => {
        event.preventDefault();
        if (busy) return;
        const scope: DsarScope = kind === 'phone' ? { tenant_id: tenant, phone: value.trim() }
            : kind === 'email' ? { tenant_id: tenant, email: value.trim() } : { tenant_id: tenant, whole_tenant: true };
        const owns = capture();
        setBusy(true);
        const result = await previewDsar(scope);
        setBusy(false);
        if (!owns()) return;
        setAnswer({ key, scope, manifest: result.error ? undefined : result.data,
            error: result.error ? serverMessage(result.error) : (result.data?.counts ? undefined : 'The server returned an incomplete answer.') });
    };

    const download = (scope: DsarScope) => action.open({
        title: 'Export this data?',
        message: 'The file holds personal data. Keep it private, send it only to the person it belongs to, and delete your copy afterwards. The export is recorded.',
        confirmLabel: 'Export file',
        run: async () => { saveFile(await exportDsar(scope), 'data-request.zip'); return {}; },
    });

    return (
        <>
            <Saved action={action} />
            <OpsCard title="Who is it about?">
                <form className="ops-form" onSubmit={(event) => void preview(event)}>
                    <TenantFilter includeArchived value={tenant} onChange={setTenant} label="Workspace" searchLabel="Find a workspace" emptyLabel="Choose a workspace" />
                    <Field label="Find by">
                        <select className="filter-select" value={kind} onChange={(event) => { setKind(event.target.value as Kind); setValue(''); }}>
                            <option value="phone">Phone number</option><option value="email">Email address</option><option value="whole_tenant">The whole workspace</option>
                        </select>
                    </Field>
                    {kind !== 'whole_tenant' && (
                        <Field label={kind === 'phone' ? 'Phone number' : 'Email address'} help={kind === 'phone' ? 'Start with + and the country code.' : undefined}>
                            <input className="form-input" name="subject" type={kind === 'phone' ? 'tel' : 'email'} autoComplete="off" value={value} onChange={(event) => setValue(event.target.value)} />
                        </Field>
                    )}
                    <div className="ops-wide">
                        <button type="submit" className="btn btn-primary" disabled={busy || !tenant || (kind !== 'whole_tenant' && !value.trim())}>
                            {busy ? 'Looking…' : 'Show what is stored'}
                        </button>
                    </div>
                </form>
                {current?.error && <div className="error-banner" role="alert"><p>{current.error}</p></div>}
            </OpsCard>
            {current?.manifest && !current.error && <Preview manifest={current.manifest} onExport={() => download(current.scope)} />}
            <ConfirmDialog action={action} />
        </>
    );
}

function Preview({ manifest, onExport }: { manifest: DsarManifest; onExport: () => void }) {
    const counts = Object.entries(manifest.counts);
    return (
        <OpsCard title="What is stored">
            <div className="info-banner">This is not everything the company holds about a person. Check the two lists below before answering them.</div>
            {manifest.legal_hold && <div className="info-banner">A legal hold is active for this workspace. Do not delete anything.</div>}
            {counts.length === 0 ? <div className="empty-state"><p>Nothing was found.</p></div> : (
                <Table label="Records found" head={['Kind of record', 'How many']}>
                    {counts.map(([name, count]) => <tr key={name}><td>{words(name)}</td><td>{count}</td></tr>)}
                </Table>
            )}
            <Facts items={[
                ['Complete for the records it covers', manifest.complete ? 'Yes' : 'No, something is missing'],
                ['Problems', manifest.issues.map((issue) => `${words(issue.code)}${issue.table ? ` (${words(issue.table)})` : ''}`).join(', ')],
                ['Missing record types', manifest.missing_tables.map(words).join(', ')],
            ]} />
            <h4>Not included in the file</h4>
            <ul>{manifest.retained_or_unimplemented_scopes.map((item) => <li key={item.scope}><strong>{words(item.scope)}</strong>: {item.reason}</li>)}</ul>
            <p><strong>The file holds personal data.</strong></p>
            <button type="button" className="btn btn-primary" onClick={onExport}>Export as a file</button>
        </OpsCard>
    );
}
