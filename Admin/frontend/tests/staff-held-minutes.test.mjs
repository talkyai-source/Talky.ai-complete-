// Held minutes (GET /admin/billing-holds) and "Release without charge".
import assert from 'node:assert/strict';
import test from 'node:test';
import { createHash } from 'node:crypto';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { el, act, dom, state, render, response, text, find, button, click, settle, deferred } from './bh-harness.mjs';

const built = await build({ stdin: { contents: `export { HeldMinutesCard } from './src/components/HeldMinutesCard'; export { api } from './src/lib/api';`,
    resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'ts' }, bundle: true, write: false, platform: 'node',
    format: 'cjs', packages: 'external', define: { 'import.meta.env': '{}' }, jsx: 'automatic', loader: { '.css': 'empty' } });
const loaded = { exports: {} };
new Function('require', 'module', 'exports', built.outputFiles[0].text)(createRequire(import.meta.url), loaded, loaded.exports);
const H = loaded.exports;

const id = (n) => `00000000-0000-4000-8000-${String(n).padStart(12, '0')}`;
const call = (n, hold_reason, extra = {}) => ({ call_id: id(n), tenant_id: id(n + 100), tenant_name: `Customer ${n}`,
    created_at: '2026-12-20T10:00:00Z', duration_seconds: 125, hold_reason, ...extra });
let held, write;
const writes = () => state.requests.filter((request) => request.method !== 'GET');
const draw = async (items) => {
    held = items;
    H.api.setToken('synthetic-held');
    state.route = (request) => request.method === 'POST' ? write(request) : response({ items: held });
    await render(el(H.HeldMinutesCard));
    await settle();
};
const set = async (selector, value) => act(async () => {
    const node = find(selector);
    const proto = node.tagName === 'TEXTAREA' ? dom.window.HTMLTextAreaElement : dom.window.HTMLInputElement;
    Object.getOwnPropertyDescriptor(proto.prototype, 'value').set.call(node, value);
    node.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
});
const pick = async () => act(async () => {
    const node = find('#release-file');
    Object.defineProperty(node, 'files', { configurable: true, value: [new File(['synthetic record'], 'record.csv')] });
    node.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
});
const openRelease = async (name) => {
    await act(async () => find(`button[aria-label^="Release without charge: ${name},"]`).click());
};
const fill = async () => { await pick(); await set('#release-reference', ' CDR-991 '); await set('#release-reason', ' No answer in the record '); };

test('lists calls in plain words; no holds says so', async () => {
    await draw([call(1, 'provider_answer_ambiguous'), call(2, 'settlement_switch_disabled', { duration_seconds: null })]);
    assert.match(text(), /Customer 1.*2 min 5 s.*We could not tell if the call was answered\./);
    assert.match(text(), /Customer 2.*Not recorded.*Billing settlement was switched off\.An engineer must decide\./);
    assert.match(text(), /Charging for a call needs an engineer\./);
    await draw([]);
    await click('Refresh held minutes');
    await settle();
    assert.match(text(), /No minutes are held\./);
});

for (const [reason, evidence] of [['provider_answer_ambiguous', 'carrier_cdr'], ['usage_exceeded_reservation', 'provider_usage_record']]) {
    test(`release (${reason}) sends the file's code, not the file, once and with one key`, async () => {
        const gate = deferred();
        write = () => gate.promise;
        await draw([call(1, reason)]);
        await openRelease('Customer 1');
        assert.match(find('[role="dialog"]').textContent, /The file is not uploaded or stored\./);
        assert.equal(button('Cancel').disabled, false);
        const submit = () => find('[role="dialog"] button[type="submit"]');
        await fill();
        await set('#release-reason', 'short');
        assert.equal(submit().disabled, true);
        assert.equal(writes().length, 0);
        await set('#release-reason', ' No answer in the record ');
        await act(async () => { const node = submit(); node.click(); node.click(); });
        await settle();
        assert.equal(writes().length, 1);
        assert.equal(writes()[0].path, `/api/v1/admin/inbound/tenants/${id(101)}/calls/${id(1)}/billing-hold/resolve`);
        assert.deepEqual(writes()[0].body, { hold_reason: reason, decision: 'release_unanswered', evidence_type: evidence,
            evidence_reference: 'CDR-991', evidence_sha256: createHash('sha256').update('synthetic record').digest('hex'),
            adjudication_reason: 'No answer in the record' });
        assert.match(writes()[0].headers['Idempotency-Key'], /^[0-9a-f-]{36}$/);
        held = [];
        await act(async () => gate.resolve(response({ call_id: id(1), billing_status: 'released' })));
        await settle();
        assert.equal(find('[role="dialog"]') === null, true);
        assert.match(text(), /Released without charge: Customer 1/);
        assert.match(text(), /No minutes are held\./);
    });
}

test('a refusal keeps the dialog; an unclear answer is retried with the same key', async () => {
    let status = 503;
    write = () => response({ error: { code: 'inbound_hold_resolution_unconfirmed', message: 'The result is not confirmed.' } }, status);
    await draw([call(1, 'provider_answer_ambiguous')]);
    await openRelease('Customer 1');
    await fill();
    const send = async () => { await act(async () => find('[role="dialog"] button[type="submit"]').click()); await settle(); };
    await send();
    assert.match(find('[role="dialog"] [role="alert"]').textContent, /The result is not confirmed\./);
    status = 409;
    await send();
    await send();
    const keys = writes().map((request) => request.headers['Idempotency-Key']);
    assert.equal(keys[0], keys[1]);
    assert.notEqual(keys[1], keys[2]);
});
