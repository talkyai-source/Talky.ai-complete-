import { useCallback, useEffect, useState, type FormEvent } from 'react';
import { PhoneOff } from 'lucide-react';
import { TenantFilter } from '../components/TenantFilter';
import { ConfirmDialog, Field, OpsCard, OpsPage, ReadState, Saved, Table } from '../components/ops/OpsUi';
import { useConfirmedAction, useOpsRead } from '../components/ops/ops-hooks';
import { dayBound, when, words } from '../components/ops/ops-format';
import { addDnc, DNC_LIMIT, listDnc, removeDnc, type DncEntry } from '../lib/ops-api';

const SOURCES: Record<string, string> = {
    manual_admin: 'Added by staff', caller_opt_out: 'The person asked not to be called',
    regulator_complaint: 'Regulator complaint', ftc_national: 'National do-not-call register', bulk_import: 'Imported list', manual: 'Added by staff',
};
const source = (value: string) => SOURCES[value] ?? words(value);

export function DoNotCallPage() {
    return (
        <OpsPage icon={<PhoneOff />} title="Do not call" description="Numbers the system will not call.">
            <Content />
        </OpsPage>
    );
}

function Content() {
    const [tenant, setTenant] = useState('');
    const [typed, setTyped] = useState('');
    const [search, setSearch] = useState('');
    useEffect(() => {
        const timer = setTimeout(() => setSearch(typed.replace(/\D/g, '')), 300);
        return () => clearTimeout(timer);
    }, [typed]);

    // The server's list for a workspace also holds the everyone list and does not say which is which,
    // so the everyone list is read too and compared.
    const load = useCallback(async () => {
        const [list, shared] = await Promise.all([
            listDnc({ tenant_id: tenant, phone_number: search }),
            tenant ? listDnc({ phone_number: search }) : Promise.resolve(null),
        ]);
        if (list.error || !Array.isArray(list.data)) return { error: list.error };
        const everyone = shared === null ? null : Array.isArray(shared.data) && !shared.error ? shared.data : undefined;
        if (everyone === undefined) return { error: shared?.error };
        const ids = new Set(everyone?.map((entry) => entry.id));
        const complete = everyone === null || everyone.length < DNC_LIMIT;
        return { data: list.data.map((entry) => ({
            ...entry,
            scope: !tenant || ids.has(entry.id) ? 'Everyone' : complete ? 'This workspace' : 'Unknown',
        })) };
    }, [tenant, search]);
    const read = useOpsRead(load);
    const action = useConfirmedAction();

    const remove = (entry: DncEntry & { scope: string }) => action.open({
        title: 'Remove this number?',
        message: `${entry.normalized_number} can be called again${entry.scope === 'Everyone' ? ' by every workspace' : ''}. If the number is listed more than once, remove each line.`,
        confirmLabel: 'Remove', variant: 'danger',
        run: () => removeDnc(entry.id), done: read.reload,
    });

    return (
        <>
            <Saved action={action} />
            <OpsCard title="Blocked numbers" note={read.data ? `${read.data.length} shown` : undefined}>
                <div className="ops-toolbar">
                    <TenantFilter includeArchived value={tenant} onChange={setTenant} label="Workspace"
                        searchLabel="Find a workspace" emptyLabel="Everyone list only" />
                    <Field label="Search by number">
                        <input className="search-input" type="search" inputMode="tel" value={typed} onChange={(event) => setTyped(event.target.value)} />
                    </Field>
                </div>
                <p className="ops-muted">{tenant ? 'This workspace’s numbers and the numbers blocked for everyone.'
                    : 'Numbers blocked for everyone. Choose a workspace to see its own numbers as well.'}</p>
                {read.data && read.data.length >= DNC_LIMIT && <p className="info-banner">Only the newest {DNC_LIMIT} are shown. Search by number to find older ones.</p>}
                <ReadState read={read} what="the list" empty={(rows) => rows.length === 0} emptyText="No numbers match.">
                    {(rows) => (
                        <Table label="Blocked numbers" head={['Number', 'Blocked for', 'Why', 'Added', 'Until', 'Action']}>
                            {rows.map((entry) => (
                                <tr key={entry.id}>
                                    <td>{entry.normalized_number}</td>
                                    <td>{entry.scope}</td>
                                    <td>{source(entry.source)}{entry.reason && <div className="ops-muted">{entry.reason}</div>}</td>
                                    <td>{when(entry.created_at)}</td>
                                    <td>{!entry.expires_at ? 'No end date' : new Date(entry.expires_at) > new Date() ? when(entry.expires_at)
                                        : `Ended ${when(entry.expires_at)}. This number can be called again.`}</td>
                                    <td><button className="btn btn-secondary" aria-label={`Remove ${entry.normalized_number}`} onClick={() => remove(entry)}>Remove</button></td>
                                </tr>
                            ))}
                        </Table>
                    )}
                </ReadState>
            </OpsCard>
            <AddNumber tenant={tenant} action={action} reload={read.reload} />
            <ConfirmDialog action={action} />
        </>
    );
}

function AddNumber({ tenant, action, reload }: { tenant: string; action: ReturnType<typeof useConfirmedAction>; reload: () => void }) {
    const [number, setNumber] = useState('');
    const [why, setWhy] = useState('manual_admin');
    const [reason, setReason] = useState('');
    const [until, setUntil] = useState('');
    const scope = tenant ? 'the workspace chosen above' : 'every workspace';
    const submit = (event: FormEvent) => {
        event.preventDefault();
        const body = { phone_number: number.trim(), source: why, reason: reason.trim() || undefined, expires_at: dayBound(until, true) };
        action.open({
            title: 'Block this number?',
            message: `${body.phone_number} will not be called by ${scope}.`,
            confirmLabel: 'Block number',
            run: () => addDnc(tenant, body),
            done: () => { setNumber(''); setReason(''); setUntil(''); reload(); },
        });
    };
    return (
        <OpsCard title="Add a number">
            <p className="ops-muted">It will be blocked for {scope}.</p>
            <form className="ops-form" onSubmit={submit}>
                <Field label="Phone number" help="Start with + and the country code.">
                    <input className="form-input" name="phone" type="tel" required pattern="\s*\+[0-9 ().\-]{7,24}" title="Start with + and the country code, for example +44 20 7946 0000" value={number} onChange={(event) => setNumber(event.target.value)} />
                </Field>
                <Field label="Why">
                    <select className="filter-select" value={why} onChange={(event) => setWhy(event.target.value)}>
                        {['manual_admin', 'caller_opt_out', 'regulator_complaint', 'ftc_national'].map((value) => <option key={value} value={value}>{SOURCES[value]}</option>)}
                    </select>
                </Field>
                <Field label="Note (optional)">
                    <input className="form-input" maxLength={512} value={reason} onChange={(event) => setReason(event.target.value)} />
                </Field>
                <Field label="Block until (optional)" help="Leave empty to block with no end date.">
                    <input className="form-input" type="date" min={new Date().toLocaleDateString('en-CA')} max="9999-12-31" value={until} onChange={(event) => setUntil(event.target.value)} />
                </Field>
                <div className="ops-wide"><button type="submit" className="btn btn-primary" disabled={!number.trim().startsWith('+')}>Add number</button></div>
            </form>
        </OpsCard>
    );
}
