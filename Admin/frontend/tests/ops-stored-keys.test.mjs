// "Stored keys": /admin/secrets (secrets.py).
import assert from 'node:assert/strict';
import test from 'node:test';
import { response, state, text } from './bh-harness.mjs';
import { TENANT, confirm, dialog, draw, field, html, path, press, reason, refusal, type, writes } from './ops-harness.mjs';

const key = (id, extra = {}) => ({ secret_id: id, tenant_id: TENANT, secret_type: 'TENANT_API_KEY', secret_name: 'CRM key', description: null,
    version: 2, created_at: '2026-12-01T00:00:00Z', updated_at: '2026-12-01T00:00:00Z', expires_at: '2027-03-01T00:00:00Z',
    last_accessed_at: null, access_count: 0, status: 'active', permissions: {}, rotated_from: null, rotated_to: null, ...extra });
const ID = '80000000-0000-4000-8000-000000000001';
const platform = key('80000000-0000-4000-8000-000000000002', { tenant_id: null, secret_type: 'PLATFORM', secret_name: 'Mail password' });
const base = `/admin/secrets/tenants/${TENANT}/secrets`;
const answers = (write) => (request, url) => {
    if (request.method !== 'GET') return write?.(request);
    if (url.pathname === '/admin/secrets/platform/secrets') return response({ secrets: [platform] });
    if (url.pathname === base) return response({ secrets: [key(ID)] });
    if (url.pathname === '/admin/secrets/expiring') return response({ secrets: [], count: 0 });
};
const workspace = async (write) => {
    await draw('StoredKeysPage', answers(write));
    await type(field('Show keys for'), 'workspace');
    await type('[aria-label="Workspace"]', TENANT);
};

test('platform keys list names and dates; replacing sends the value once and leaves nothing behind', async () => {
    await draw('StoredKeysPage', answers(() => response({ rotated: true, new_secret_id: ID })));
    assert.match(text(), /Mail password/); assert.match(text(), /Platform key/); assert.match(text(), /No key expires/);
    assert.equal(state.host.querySelector('tbody').textContent.includes('Revoke'), false, 'the server has no platform revoke');
    await press('Replace');
    const input = state.host.querySelector('input[name="secret_value"]');
    assert.equal(input.type, 'password'); assert.equal(input.getAttribute('autocomplete'), 'new-password');
    await type(input, 'SYNTHETIC-NEW-VALUE');
    await type('input[name="grace"]', '12');
    await press('Replace', input.closest('form'));
    assert.match(dialog().textContent, /A service that already uses the old one keeps using it until you change it there/);
    assert.match(text(), /Changing a key here does not change the key a service already uses/);
    await confirm('Replace key');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['POST', `/admin/secrets/platform/secrets/${platform.secret_id}/rotate`,
        { grace_period_hours: 12, value: { value: 'SYNTHETIC-NEW-VALUE' } }]]);
    assert.equal(html().includes('SYNTHETIC-NEW-VALUE'), false);
});

test('a new API key is shown once with a copy button, then removed', async () => {
    await workspace(() => response({ secret_id: ID, secret_name: 'Zapier', api_key: 'tk_test_SYNTHETIC', warning: 'once' }));
    await type(field('Name'), 'Zapier');
    await press('Create key');
    await confirm('Create key');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]),
        [['POST', base, { secret_name: 'Zapier', secret_type: 'TENANT_API_KEY', value: {}, rotation_days: 90, test_key: false }]]);
    assert.match(text(), /tk_test_SYNTHETIC/); assert.match(text(), /cannot be shown again/);
    let copied = '';
    Object.defineProperty(navigator, 'clipboard', { configurable: true, value: { writeText: async (value) => { copied = value; } } });
    await press('Copy');
    assert.equal(copied, 'tk_test_SYNTHETIC'); assert.match(text(), /Copied\./);
    await press('Done, remove it from the screen');
    assert.equal(html().includes('SYNTHETIC'), false);
    assert.equal(JSON.stringify({ ...localStorage }).includes('SYNTHETIC'), false);
});

test('a refused create shows the message, clears the typed value and cannot be re-sent', async () => {
    await workspace(() => refusal('Cannot create secrets for other tenant'));
    await type(field('Name'), 'Hook');
    await type(field('Type'), 'WEBHOOK_HMAC');
    await type('input[name="secret_value"]', 'SYNTHETIC-HMAC');
    await press('Create key');
    await confirm('Create key');
    assert.match(dialog().textContent, /Cannot create secrets for other tenant/);
    assert.equal(html().includes('SYNTHETIC-HMAC'), false);
    assert.equal([...dialog().querySelectorAll('button')].find((node) => node.textContent === 'Create key').disabled, true);
});

test('409 on replace shows the server message and reloads the list; revoke and compromised send the reason', async () => {
    await workspace((request) => request.path.endsWith('/rotate') ? refusal('This secret was already replaced or revoked', 409)
        : response({ revoked: true }));
    const lists = () => state.requests.filter((r) => path(r) === `${base}?include_inactive=false`).length;
    await press('Replace');
    await press('Replace', state.host.querySelector('form.ops-form'));
    const before = lists();
    await confirm('Replace key');
    assert.match(dialog().textContent, /already replaced or revoked/);
    assert.ok(lists() > before, 'the list is read again');
    assert.deepEqual(writes()[0].body, { grace_period_hours: 24 });
    await press('Cancel', dialog());
    await press('Revoke');
    await reason('staff member left');
    await confirm('Revoke key');
    await press('Compromised');
    await reason('posted online');
    await confirm('Mark as compromised');
    assert.deepEqual(writes().slice(1).map((r) => [r.method, path(r)]), [
        ['DELETE', `${base}/${ID}?reason=staff+member+left`], ['POST', `${base}/${ID}/compromise?reason=posted+online`],
    ]);
});
