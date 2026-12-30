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

/** [label, help] for each type and action the server checks. */
const TYPES: Record<string, [string, string]> = {
    velocity_spike: ['Many calls in a short time', 'Counts the calls started.'],
    repeat_number: ['Same number again and again', 'Counts the calls to one number.'],
    sequential_dialing: ['Numbers in a row', 'Counts the length of a run of numbers that follow each other.'],
    toll_fraud: ['Calls to high-risk countries', 'Counts the calls to countries known for phone fraud.'],
    international_spike: ['Many different countries', 'Counts the different countries called.'],
    short_duration_pattern: ['Many very short calls', 'Counts answered calls under 10 seconds.'],
    wangiri: ['Very short calls to the same number', 'Counts the calls to one number under 5 seconds.'],
};
const ACTIONS: Record<string, [string, string]> = {
    flag: ['Only record it', 'Calls go on. An alert is kept.'],
    warn: ['Record it as a warning', 'Calls go on. A warning is kept.'],
    throttle: ['Slow down: calls wait', 'Calls wait and go out later.'],
    block: ['Stop calls while it lasts', 'No matching call goes out while the limit is reached.'],
};
/** Why the server no longer takes an older type or action. */
const RETIRED: Record<string, string> = {
    premium_rate: 'Premium-rate numbers are always blocked.',
    after_hours: 'Use calling hours in the call limits.',
    suspend: 'Automatic suspension is not available.',
};
const label = (known: Record<string, [string, string]>, value: string) => known[value]?.[0] ?? `${words(value)} (not checked)`;
const stops = (action: string) => action === 'throttle' || action === 'block';
const fromOne = (text: string) => /^\d+$/.test(text) && Number(text) >= 1;

export function AbuseRules({ tenant }: { tenant: string }) {
    const load = useCallback(() => listAbuseRules(tenant), [tenant]);
    const read = useOpsRead(load);
    const action = useConfirmedAction();
    const [editing, setEditing] = useState<{ rule: AbuseRule | null } | null>(null);
    const scope = tenant ? 'this workspace' : 'every workspace';

    const toggle = (rule: AbuseRule) => action.open({
        title: rule.is_active ? 'Turn this rule off?' : 'Turn this rule on?',
        message: `"${rule.rule_name}" will be saved as ${rule.is_active ? 'off' : 'on'} for ${rule.tenant_id ? 'this workspace' : 'every workspace'}.`,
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
                <p className="info-banner">Rules are checked before each outbound call. The alerts above also come from fixed limits.</p>
                <ReadState read={read} what="the rules" empty={(rows) => rows.length === 0} emptyText={`No rules are set for ${scope}.`}>
                    {(rows) => (
                        <Table label="Detection rules" head={['Rule', 'Checks for', 'When found', 'Warn at', 'Stop at', 'Minutes', 'On', 'Actions']}>
                            {rows.map((rule) => (
                                <tr key={rule.id}>
                                    <td>{rule.rule_name}</td>
                                    <td>{label(TYPES, rule.rule_type)}</td>
                                    <td>{label(ACTIONS, rule.action_on_trigger)}</td>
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

    const known = Boolean(TYPES[type] && ACTIONS[what]);
    const stop = stops(what) ? block : '';
    const numbers = {
        warn: warn !== '' && !fromOne(warn) ? 'Enter a whole number from 1.'
            : !stops(what) && warn === '' ? 'Enter the number to warn at.'
                : warn !== '' && stop !== '' && Number(warn) > Number(stop) ? 'Warn at cannot be above Stop at.' : '',
        stop: !stops(what) ? '' : block === '' ? 'Enter the number to stop at.' : !fromOne(block) ? 'Enter a whole number from 1.' : '',
        minutes: fromOne(minutes) && Number(minutes) <= 1440 ? '' : 'Enter a whole number from 1 to 1440.',
    };
    const ready = Boolean(name.trim()) && known && !numbers.warn && !numbers.stop && !numbers.minutes;
    const submit = (event: FormEvent) => {
        event.preventDefault();
        if (!ready) return;
        let parameters: unknown;
        try { parameters = JSON.parse(settings.trim() || '{}'); } catch { parameters = null; }
        if (!parameters || typeof parameters !== 'object' || Array.isArray(parameters)) {
            setProblem('Extra settings must look like {"name": value}.');
            return;
        }
        setProblem('');
        const body: AbuseRuleInput = {
            rule_name: name.trim(), rule_type: type, action_on_trigger: what, parameters: parameters as Record<string, unknown>,
            warn_threshold: warn === '' ? null : Number(warn), block_threshold: stop === '' ? null : Number(stop),
            analysis_window_minutes: Number(minutes), priority: Number(priority), is_active: on,
        };
        const scope = (rule ? rule.tenant_id : tenant) ? 'this workspace' : 'every workspace';
        action.open({
            title: rule ? 'Save this rule?' : 'Create this rule?',
            message: `"${body.rule_name}" applies to ${scope}. When found: ${label(ACTIONS, what)}.`,
            confirmLabel: 'Save rule',
            run: () => rule ? updateAbuseRule(rule.id, body) : createAbuseRule(tenant, body),
            done: saved,
        });
    };
    const number = (title: string, value: string, set: (value: string) => void,
        extra: { min?: number; max?: number; required?: boolean } = {}, help?: string, wrong = '') => (
        <Field label={title} help={help}><input className="form-input" type="number" step={1} {...extra}
            aria-invalid={wrong ? true : undefined} value={value} onChange={(event) => set(event.target.value)} />
            {wrong && <small style={{ color: 'var(--text-red)' }}>{wrong}</small>}</Field>
    );
    const REACHED = 'The number that may be reached. Stop at 5 means five go through and the next one is stopped.';
    const choose = (title: string, value: string, set: (value: string) => void, list: string[], texts: Record<string, [string, string]>) => (
        <Field label={title} help={texts[value]?.[1]}>
            <select className="filter-select" value={value} onChange={(event) => set(event.target.value)}>
                {!texts[value] && <option value={value}>{label(texts, value)}</option>}
                {list.map((item) => <option key={item} value={item}>{texts[item][0]}</option>)}
            </select>
        </Field>
    );
    return (
        <OpsCard title={rule ? 'Edit rule' : 'New rule'}>
            <form className="ops-form" onSubmit={submit}>
                <Field label="Rule name"><input className="form-input" name="rule_name" required maxLength={255} value={name} onChange={(event) => setName(event.target.value)} /></Field>
                {choose('Checks for', type, setType, RULE_TYPES, TYPES)}
                {choose('When found', what, setWhat, RULE_ACTIONS, ACTIONS)}
                {number(stops(what) ? 'Warn at (optional)' : 'Warn at', warn, setWarn, { min: 1 }, REACHED, numbers.warn)}
                {stops(what) && number('Stop at', block, setBlock, { min: 1, required: true }, REACHED, numbers.stop)}
                {number('Look back (minutes)', minutes, setMinutes, { min: 1, max: 1440, required: true }, undefined, numbers.minutes)}
                {number('Order (1 is checked first)', priority, setPriority, { min: 1, max: 1000, required: true })}
                <label className="ops-field ops-check"><input type="checkbox" checked={on} onChange={(event) => setOn(event.target.checked)} />Rule is on</label>
                <div className="ops-wide">
                    <Field label="Extra settings (advanced)" help="Leave {} unless an engineer gave you values.">
                        <textarea className="form-input" rows={4} value={settings} onChange={(event) => setSettings(event.target.value)} />
                    </Field>
                </div>
                {!known && <div className="error-banner ops-wide" role="alert"><p>
                    This rule cannot be saved as it is. {[type, what].map((value) => RETIRED[value]).filter(Boolean).join(' ') || 'No call is checked for it.'} Choose
                    another option, or turn the rule off or delete it in the list.
                </p></div>}
                {problem && <div className="error-banner ops-wide" role="alert"><p>{problem}</p></div>}
                <div className="ops-actions ops-wide">
                    <button type="submit" className="btn btn-primary" disabled={!ready}>Save rule</button>
                    <button type="button" className="btn btn-secondary" onClick={close}>Cancel</button>
                </div>
            </form>
        </OpsCard>
    );
}
