import { useState, type FormEvent } from 'react';
import type { BillingPackage } from '../../lib/api';
import { formatMinorAmount } from '../../lib/money-format';
import { createBundle, updateBundle, type BundleChange } from '../../lib/ops-api';
import { currencyExponent, toMinorUnits } from './bundle-money';
import { Field, OpsCard } from './OpsUi';
import type { ConfirmedAction } from './ops-hooks';

const AUDIENCES: Record<string, string> = { subscriber: 'Subscribers', payg: 'Pay as you go' };
const money = (cents: number, currency: string) => formatMinorAmount(cents, currency, currencyExponent(currency));

/** Add a minute bundle, or change one. Audience and currency cannot change once a bundle exists. */
export function BundleForm({ bundle, action, close, saved }: {
    bundle: BillingPackage | null; action: ConfirmedAction; close: () => void; saved: () => void;
}) {
    const [code, setCode] = useState('');
    const [name, setName] = useState(bundle?.name ?? '');
    const [minutes, setMinutes] = useState(bundle ? String(bundle.minutes) : '');
    const [price, setPrice] = useState(bundle ? (bundle.price_cents / 10 ** currencyExponent(bundle.currency)).toFixed(currencyExponent(bundle.currency)) : '');
    const [currency, setCurrency] = useState(bundle?.currency ?? 'USD');
    const [audience, setAudience] = useState(bundle?.audience ?? 'payg');
    const [onSale, setOnSale] = useState(bundle?.is_active ?? true);
    const [order, setOrder] = useState(String(bundle?.sort_order ?? 0));
    const [problem, setProblem] = useState('');

    const submit = (event: FormEvent) => {
        event.preventDefault();
        setProblem('');
        const cents = toMinorUnits(price, currency);
        const count = Number(minutes), position = Number(order);
        if (cents === null) { setProblem('Enter a price above zero, for example 12.50.'); return; }
        if (!Number.isInteger(count) || count < 1) { setProblem('Minutes must be a whole number above zero.'); return; }
        if (!Number.isInteger(position) || position < 0) { setProblem('Order must be a whole number, 0 or more.'); return; }
        const next = { name: name.trim(), minutes: count, price_cents: cents, is_active: onSale, sort_order: position };
        if (!bundle) {
            const body: BillingPackage = { code: code.trim(), currency: currency.trim().toUpperCase(), audience, ...next };
            action.open({
                title: 'Add this bundle?',
                message: `${body.name}: ${body.minutes} minutes for ${money(cents, body.currency)}, ${body.is_active ? 'on sale now' : 'not on sale'}. This applies to new purchases only.`,
                confirmLabel: 'Add bundle', run: () => createBundle(body), done: saved,
            });
            return;
        }
        const changes = Object.fromEntries(Object.entries(next).filter(([key, value]) => value !== bundle[key as keyof BundleChange])) as BundleChange;
        if (Object.keys(changes).length === 0) { setProblem('Nothing has changed.'); return; }
        action.open({
            title: 'Save this bundle?',
            message: [
                `Old price: ${money(bundle.price_cents, bundle.currency)}. New price: ${money(cents, bundle.currency)}.`,
                changes.minutes === undefined ? '' : `Minutes: ${bundle.minutes} to ${count}.`,
                changes.is_active === undefined ? '' : changes.is_active ? 'It goes on sale.' : 'It is taken off sale.',
                'This applies to new purchases only.',
            ].filter(Boolean).join(' '),
            confirmLabel: 'Save bundle', run: () => updateBundle(bundle.code, changes), done: saved,
        });
    };
    return (
        <OpsCard title={bundle ? `Edit ${bundle.name}` : 'New minute bundle'}>
            <form className="ops-form" onSubmit={submit} noValidate>
                {!bundle && (
                    <Field label="Code" help="3 to 64 small letters, numbers or _. It cannot be changed later.">
                        <input className="form-input" name="code" value={code} onChange={(event) => setCode(event.target.value)} />
                    </Field>
                )}
                <Field label="Name"><input className="form-input" name="name" maxLength={128} value={name} onChange={(event) => setName(event.target.value)} /></Field>
                <Field label="Minutes"><input className="form-input" name="minutes" inputMode="numeric" value={minutes} onChange={(event) => setMinutes(event.target.value)} /></Field>
                <Field label={`Price (${currency})`}><input className="form-input" name="price" inputMode="decimal" value={price} onChange={(event) => setPrice(event.target.value)} /></Field>
                {!bundle && (
                    <>
                        <Field label="Currency"><input className="form-input" name="currency" maxLength={3} value={currency} onChange={(event) => setCurrency(event.target.value.toUpperCase())} /></Field>
                        <Field label="For">
                            <select className="filter-select" value={audience} onChange={(event) => setAudience(event.target.value)}>
                                {Object.entries(AUDIENCES).map(([value, label]) => <option key={value} value={value}>{label}</option>)}
                            </select>
                        </Field>
                    </>
                )}
                <Field label="Order in the list"><input className="form-input" name="order" inputMode="numeric" value={order} onChange={(event) => setOrder(event.target.value)} /></Field>
                <label className="ops-field ops-check"><input type="checkbox" checked={onSale} onChange={(event) => setOnSale(event.target.checked)} />On sale</label>
                {problem && <div className="error-banner ops-wide" role="alert"><p>{problem}</p></div>}
                <div className="ops-actions ops-wide">
                    <button type="submit" className="btn btn-primary" disabled={!name.trim() || (!bundle && !code.trim())}>{bundle ? 'Save changes' : 'Add bundle'}</button>
                    <button type="button" className="btn btn-secondary" onClick={close}>Cancel</button>
                </div>
            </form>
        </OpsCard>
    );
}
