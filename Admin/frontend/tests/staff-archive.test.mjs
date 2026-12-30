// Staff archive a customer (POST /admin/tenants/{id}/archive).
import assert from 'node:assert/strict';
import test from 'node:test';
import { C, act, dom, el, find, render, response, click, button, settle, state, text, deferred } from './bh-harness.mjs';

const ID = '10000000-0000-4000-8000-000000000001';
const tenant = (status = 'active') => ({ id: ID, business_name: 'Acme Ltd', plan_id: 'basic', plan_name: 'Basic', minutes_used: 1,
    minutes_allocated: 100, status, user_count: 1, campaign_count: 0, max_concurrent_calls: 2, created_at: null, updated_at: '2026-10-21T00:00:00Z' });
const saved = { id: ID, detail: 'Tenant archived', changed: true, status: 'cancelled', updated_at: '2026-10-21T00:01:00Z',
    minutes_allocated: 100, max_concurrent_calls: 2, audit_event_id: 'audit-1' };
let write, refreshed;
const writes = () => state.requests.filter((request) => request.method !== 'GET');
const open = async (status) => {
    refreshed = 0;
    state.route = (request) => request.method === 'POST' ? write(request) : response([]);
    await render(el(C.TenantsTable, { tenants: [tenant(status)], loading: false, onRefresh: () => { refreshed += 1; }, searchTerm: '',
        onSearchChange() {}, statusFilter: '', onStatusFilterChange() {} }));
    await act(async () => find('.action-menu-btn').click());
};
const reason = async (value) => act(async () => {
    const node = find('[role="dialog"] textarea');
    Object.getOwnPropertyDescriptor(dom.window.HTMLTextAreaElement.prototype, 'value').set.call(node, value);
    node.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
});

test('the question says what stops and that it can be undone; nothing is sent before a reason and Archive', async () => {
    await open();
    await click('Archive');
    const dialog = find('[role="dialog"]').textContent;
    assert.match(dialog, /New calls, made or received, will be blocked\. Calls already running are not ended\./);
    assert.match(dialog, /You can undo this with Resume subscription\./);
    assert.match(dialog, /does not cancel a Stripe or PayPal plan/);
    const confirm = [...find('[role="dialog"]').querySelectorAll('button')].find((node) => node.textContent.trim() === 'Archive');
    assert.equal(confirm.disabled, true);
    assert.equal(writes().length, 0);
});

test('archive sends the loaded version and the reason once', async () => {
    const gate = deferred();
    write = () => gate.promise;
    await open();
    await click('Archive');
    await reason(' Customer left ');
    await act(async () => { const confirm = button('Archive'); confirm.click(); confirm.click(); });
    assert.equal(writes().length, 1);
    assert.equal(writes()[0].path, `/api/v1/admin/tenants/${ID}/archive`);
    assert.deepEqual(writes()[0].body, { expected_updated_at: '2026-10-21T00:00:00Z', reason: 'Customer left' });
    await act(async () => gate.resolve(response(saved)));
    await settle();
    assert.equal(find('[role="dialog"]') === null, true);
    assert.match(find('.success-banner').textContent, /Subscription cancelled\./);
    assert.equal(refreshed, 1);
});

test('a refusal keeps the dialog open with the server message', async () => {
    write = () => response({ error: { code: 'tenant_changed', message: 'Tenant changed. Refresh and review.' } }, 409);
    await open();
    await click('Archive');
    await reason('Customer left');
    await click('Archive');
    await settle();
    assert.match(find('[role="dialog"] [role="alert"]').textContent, /Tenant changed\. Refresh and review\./);
    assert.doesNotMatch(text(), /Saved change confirmed/);
});

test('an archived customer is not offered Archive, but can be resumed', async () => {
    await open('cancelled');
    const items = [...state.host.querySelectorAll('[role="menuitem"]')].map((node) => node.textContent.trim());
    assert.deepEqual(items, ['Resume subscription', 'Edit Quota', 'Call limits']);
});
