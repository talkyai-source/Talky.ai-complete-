import { useCallback, useState, type FormEvent } from 'react';
import { ConfirmDialog, Field, OpsCard, ReadState, Saved, Table } from './OpsUi';
import { useConfirmedAction, useOpsRead } from './ops-hooks';
import { words } from './ops-format';
import { createAbuseRule, deleteAbuseRule, listAbuseRules, RULE_ACTIONS, RULE_TYPES, updateAbuseRule, type AbuseRule, type AbuseRuleInput } from '../../lib/ops-api';

/** A rule as the server takes it: PUT replaces every field, so every field is sent. */
const input = (rule: AbuseRule): AbuseRuleInput => ({
    rule_name: rule.rule_name, rule_type: rule.rule_type, parameters: rule.parameters, warn_threshold: rule.warn_threshold,
    block_threshold: rule.block_threshold, action_on_trigger: rule.action_on_trigger,
    analysis_window_minutes: rule.analysis_window_minutes, priority: rule.priority, is_active: rule.is_active,
});

const NOT_USED = 'Rules are only saved for now: no call is checked against them yet.';

export function AbuseRules({ tenant }: { tenant: string }) {
    const load = useCallback(() => listAbuseRules(tenant), [tenant]);
    const read = useOpsRead(load);
    const action = useConfirmedAction();
    const [editing, setEditing] = useState<{ rule: AbuseRule | null } | null>(null);
    const scope = tenant ? 'this workspace' : 'every workspace';

    const toggle = (rule: AbuseRule) => action.open({
        title: rule.is_active ? 'Turn this rule off?' : 'Turn this rule on?',
        message: `"${rule.rule_name}" will be saved as ${rule.is_active ? 'off' : 'on'} for ${rule.tenant_id ? 'this workspace' : 'every workspace'}. ${NOT_USED}`,
        confirmLabel: rule.is_active ? 'Turn off' : 'Turn on',
        run: () => updateAbuseRule(rule.id, { ...input(rule), is_active: !rule.is_active }), done: read.reload,
    });
    const remove = (rule: AbuseRule) => action.open({
        title: 'Delete this rule?',
        message: `"${rule.rule_name}" will be deleted for ${rule.tenant_id ? 'this workspace' : 'every workspace'}. This cannot be undone.`,
        confirmLabel: 'Delete rule', variant: 'danger',
        run: () => deleteAbuseRule(rule.id), done: () => { setEditing(null); read.reload(); },
    });

    return (
        <>
            <Saved action={action} />
            <OpsCard title="Detection rules" note={`For ${scope}`}
                actions={<button className="btn btn-secondary" onClick={() => setEditing({ rule: null })}>New rule</button>}>
                <p className="info-banner">{NOT_USED} The abuse alerts above come from fixed limits in the system.</p>
                <ReadState read={read} what="the rules" empty={(rows) => rows.length === 0} emptyText={`No rules are set for ${scope}.`}>
                    {(rows) => (
                        <Table label="Detection rules" head={['Rule', 'Checks for', 'When found', 'Warn at', 'Block at', 'Minutes', 'On', 'Actions']}>
                            {rows.map((rule) => (
                                <tr key={rule.id}>
                                    <td>{rule.rule_name}</td>
                                    <td>{words(rule.rule_type)}</td>
                                    <td>{words(rule.action_on_trigger)}</td>
                                    <td>{rule.warn_threshold ?? '-'}</td>
                                    <td>{rule.block_threshold ?? '-'}</td>
                                    <td>{rule.analysis_window_minutes}</td>
                                    <td>{rule.is_active ? 'On' : 'Off'}</td>
                                    <td><div className="ops-actions">
                                        <button className="btn btn-secondary" onClick={() => toggle(rule)}>{rule.is_active ? 'Turn off' : 'Turn on'}</button>
                                        <button className="btn btn-secondary" onClick={() => setEditing({ rule })}>Edit</button>
                                        <button className="btn btn-danger" onClick={() => remove(rule)}>Delete</button>
                                    </div></td>
                                </tr>
                            ))}
                        </Table>
                    )}
                </ReadState>
            </OpsCard>
            {editing && <RuleForm key={editing.rule?.id ?? 'new'} rule={editing.rule} tenant={tenant} action={action}
                close={() => setEditing(null)} saved={() => { setEditing(null); read.reload(); }} />}
            <ConfirmDialog action={action} />
        </>
    );
}

function RuleForm({ rule, tenant, action, close, saved }: {
    rule: AbuseRule | null; tenant: string; action: ReturnType<typeof useConfirmedAction>; close: () => void; saved: () => void;
}) {
    const [name, setName] = useState(rule?.rule_name ?? '');
    const [type, setType] = useState(rule?.rule_type ?? RULE_TYPES[0]);
    const [what, setWhat] = useState(rule?.action_on_trigger ?? 'flag');
    const [warn, setWarn] = useState(rule?.warn_threshold?.toString() ?? '');
    const [block, setBlock] = useState(rule?.block_threshold?.toString() ?? '');
    const [minutes, setMinutes] = useState(String(rule?.analysis_window_minutes ?? 60));
    const [priority, setPriority] = useState(String(rule?.priority ?? 100));
    const [on, setOn] = useState(rule?.is_active ?? true);
    const [settings, setSettings] = useState(JSON.stringify(rule?.parameters ?? {}, null, 2));
    const [problem, setProblem] = useState('');

    const submit = (event: FormEvent) => {
        event.preventDefault();
        let parameters: unknown;
        try { parameters = JSON.parse(settings.trim() || '{}'); } catch { parameters = null; }
        if (!parameters || typeof parameters !== 'object' || Array.isArray(parameters)) {
            setProblem('Extra settings must look like {"name": value}.');
            return;
        }
        setProblem('');
        const body: AbuseRuleInput = {
            rule_name: name.trim(), rule_type: type, action_on_trigger: what, parameters: parameters as Record<string, unknown>,
            warn_threshold: warn === '' ? null : Number(warn), block_threshold: block === '' ? null : Number(block),
            analysis_window_minutes: Number(minutes), priority: Number(priority), is_active: on,
        };
        const scope = (rule ? rule.tenant_id : tenant) ? 'this workspace' : 'every workspace';
        action.open({
            title: rule ? 'Save this rule?' : 'Create this rule?',
            message: `"${body.rule_name}" applies to ${scope}. When found: ${words(what)}. ${NOT_USED}`,
            confirmLabel: 'Save rule',
            run: () => rule ? updateAbuseRule(rule.id, body) : createAbuseRule(tenant, body),
            done: saved,
        });
    };
    const number = (label: string, value: string, set: (value: string) => void, extra: { min?: number; max?: number; required?: boolean } = {}) => (
        <Field label={label}><input className="form-input" type="number" step={1} {...extra} value={value} onChange={(event) => set(event.target.value)} /></Field>
    );
    return (
        <OpsCard title={rule ? 'Edit rule' : 'New rule'}>
            <form className="ops-form" onSubmit={submit}>
                <Field label="Rule name"><input className="form-input" name="rule_name" required maxLength={255} value={name} onChange={(event) => setName(event.target.value)} /></Field>
                <Field label="Checks for">
                    <select className="filter-select" value={type} onChange={(event) => setType(event.target.value)}>
                        {RULE_TYPES.map((value) => <option key={value} value={value}>{words(value)}</option>)}
                    </select>
                </Field>
                <Field label="When found">
                    <select className="filter-select" value={what} onChange={(event) => setWhat(event.target.value)}>
                        {RULE_ACTIONS.map((value) => <option key={value} value={value}>{words(value)}</option>)}
                    </select>
                </Field>
                {number('Warn at (optional)', warn, setWarn)}
                {number('Block at (optional)', block, setBlock)}
                {number('Look back (minutes)', minutes, setMinutes, { min: 1, required: true })}
                {number('Order (1 is checked first)', priority, setPriority, { min: 1, max: 1000, required: true })}
                <label className="ops-field ops-check"><input type="checkbox" checked={on} onChange={(event) => setOn(event.target.checked)} />Rule is on</label>
                <div className="ops-wide">
                    <Field label="Extra settings (advanced)" help="Leave {} unless an engineer gave you values.">
                        <textarea className="form-input" rows={4} value={settings} onChange={(event) => setSettings(event.target.value)} />
                    </Field>
                </div>
                {problem && <div className="error-banner ops-wide" role="alert"><p>{problem}</p></div>}
                <div className="ops-actions ops-wide">
                    <button type="submit" className="btn btn-primary" disabled={!name.trim()}>Save rule</button>
                    <button type="button" className="btn btn-secondary" onClick={close}>Cancel</button>
                </div>
            </form>
        </OpsCard>
    );
}
