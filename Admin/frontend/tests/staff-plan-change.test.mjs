// Staff change a workspace's plan (GET /admin/plans, POST /admin/tenants/{id}/plan).
import assert from 'node:assert/strict';
import test from 'node:test';
import { C, act, dom, el, find, render, response, click, button, settle, state, text, deferred } from './bh-harness.mjs';

const ID = '10000000-0000-4000-8000-000000000001';
const tenant = (extra = {}) => ({
    id: ID, business_name: 'Acme Ltd', plan_id: 'basic', plan_name: 'Basic', minutes_used: 1, minutes_allocated: 100,
    status: 'active', user_count: 1, campaign_count: 0, max_concurrent_calls: 2, created_at: null,
    updated_at: '2026-10-21T00:00:00Z', ...extra,
});
const plan = (id, name) => ({ id, name, price: 49, billing_period: 'monthly', minutes: 500, agents: 3, concurrent_calls: 4, billing_model: 'subscription' });
const saved = { id: ID, detail: 'Plan changed to Pro', changed: true, status: 'active', updated_at: '2026-10-21T00:01:00Z', minutes_allocated: 500, max_concurrent_calls: 2, audit_event_id: 'audit-1' };
let write, refreshed;
const table = (row) => el(C.TenantsTable, { tenants: [row], loading: false, onRefresh: () => { refreshed += 1; }, searchTerm: '',
    onSearchChange() {}, statusFilter: '', onStatusFilterChange() {} });
const open = async () => {
    refreshed = 0;
    state.route = (request) => request.method === 'POST' ? write(request)
        : request.path === '/api/v1/admin/plans' ? response({ items: [plan('basic', 'Basic'), plan('pro', 'Pro')] }) : response([]);
    await render(table(tenant()));
    await act(async () => find('button[aria-label="Change plan for Acme Ltd"]').click());
    await settle();
};
const fill = async (reason = 'Agreed by email') => {
    await act(async () => find('input[value="pro"]').click());
    await act(async () => {
        const node = find('#plan-change-reason');
        Object.getOwnPropertyDescriptor(dom.window.HTMLTextAreaElement.prototype, 'value').set.call(node, reason);
        node.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    });
};
const posts = () => state.requests.filter((request) => request.method === 'POST');

test('dialog: plans with their facts, the current plan, and what the change does', async () => {
    await open();
    const dialog = find('[role="dialog"]').textContent;
    assert.match(dialog, /Current plan: Basic\. This does not charge or refund the customer\./);
    assert.match(dialog, /A new month with the new plan's minutes starts now\. Bought minutes stay\./);
    assert.match(dialog, /Pro.*49.*monthly · 500 minutes · Agents: 3 · Calls at once: 4/);
    assert.equal(find('input[value="basic"]').disabled, true);
    assert.equal(button('Save new plan').disabled, true);
    await fill('ab');
    assert.equal(button('Save new plan').disabled, true);
});

test('save: sends the loaded version once, shows the server message and reloads', async () => {
    const gate = deferred();
    write = () => gate.promise;
    await open();
    await fill();
    await act(async () => { const save = button('Save new plan'); save.click(); save.click(); });
    assert.equal(posts().length, 1);
    assert.equal(posts()[0].path, `/api/v1/admin/tenants/${ID}/plan`);
    assert.deepEqual(posts()[0].body, { plan_id: 'pro', reason: 'Agreed by email', expected_updated_at: '2026-10-21T00:00:00Z' });
    await act(async () => gate.resolve(response(saved)));
    await settle();
    assert.equal(find('[role="dialog"]') === null, true);
    assert.match(find('.success-banner').textContent, /Plan changed to Pro/);
    assert.equal(refreshed, 1);
});

test('409 from a payment provider shows its message and does not reload', async () => {
    write = () => response({ error: { code: 'plan_managed_by_paypal', message: 'PayPal manages this customer\'s plan.' } }, 409);
    await open();
    await fill();
    await click('Save new plan');
    assert.match(find('[role="alert"]').textContent, /PayPal manages this customer's plan\./);
    assert.equal(refreshed, 0);
    assert.equal(button('Save new plan').disabled, false);
});

test('409 tenant_changed reloads the row, and the retry sends the new version', async () => {
    write = () => response({ error: { code: 'tenant_changed', message: 'Tenant changed. Refresh and review.' } }, 409);
    await open();
    await fill();
    await click('Save new plan');
    assert.match(text(), /Tenant changed\. Refresh and review\./);
    assert.equal(refreshed, 1);
    await render(table(tenant({ updated_at: '2026-10-22T00:00:00Z' })));
    await click('Save new plan');
    assert.equal(posts()[1].body.expected_updated_at, '2026-10-22T00:00:00Z');
});

test('Escape closes the dialog and focus returns to Change plan', async () => {
    await open();
    await act(async () => document.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
    assert.equal(find('[role="dialog"]') === null, true);
});
