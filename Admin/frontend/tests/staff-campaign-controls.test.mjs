// Staff pause and stop one customer's outbound campaign (admin/staff_controls.py).
import assert from 'node:assert/strict';
import test from 'node:test';
import { C, act, dom, el, find, render, response, click, button, settle, state, text, deferred } from './bh-harness.mjs';

const item = (n, extra = {}) => ({
    id: `10000000-0000-4000-8000-${String(n).padStart(12, '0')}`, tenant_id: 't1', tenant_name: 'Acme Ltd',
    name: `Campaign ${n}`, status: 'running', direction: 'outbound', created_at: null, updated_at: null, started_at: null,
    contacts: 1, calls: 1, live_calls: 2, ...extra,
});
let items, write;
const draw = async (rows) => {
    items = rows;
    state.route = (request) => request.method === 'POST' ? write(request)
        : request.path.startsWith('/api/v1/admin/campaigns') ? response({ items, total: items.length, page: 1, page_size: 20 }) : response([]);
    await render(el(C.CampaignsTable));
    await settle();
};
const rowButtons = (row) => [...state.host.querySelectorAll('tbody tr')[row].querySelectorAll('button')].map((node) => node.textContent);
const press = async (label) => { await act(async () => find(`button[aria-label="${label}"]`).click()); };
const type = async (value) => {
    await act(async () => {
        const node = find('textarea');
        Object.getOwnPropertyDescriptor(dom.window.HTMLTextAreaElement.prototype, 'value').set.call(node, value);
        node.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    });
};
const posts = () => state.requests.filter((request) => request.method === 'POST');
const reads = () => state.requests.filter((request) => request.method === 'GET' && request.path.startsWith('/api/v1/admin/campaigns'));

test('buttons: Pause for running, Stop for running or paused, nothing for inbound or other states', async () => {
    await draw([item(1), item(2, { status: 'paused' }), item(3, { direction: 'inbound' }), item(4, { status: 'draft' }), item(5, { status: 'stopped' })]);
    assert.deepEqual([0, 1, 2, 3, 4].map(rowButtons), [['Pause', 'Stop'], ['Stop'], [], [], []]);
});

test('pause: asks first with campaign, workspace and live calls; needs a reason; says what happened to the calls and reloads', async () => {
    write = () => response({ message: `Campaign ${item(1).id} paused`, termination_summary: { status: 'partial', deferred: 2 } });
    await draw([item(1)]);
    await press('Pause Campaign 1');
    assert.equal(find('.modal-message').textContent,
        'Pause the campaign "Campaign 1" of the workspace "Acme Ltd"? Any live call will be cut off now (2 when this list was loaded). Waiting contacts stay in the campaign.');
    assert.equal(posts().length, 0);
    assert.equal(button('Pause campaign').disabled, true);
    await type('ab');
    assert.equal(button('Pause campaign').disabled, true);
    await type('a'.repeat(501));
    assert.equal(button('Pause campaign').disabled, true);
    await type('  Complaint from a callee  ');
    const before = reads().length;
    await click('Pause campaign');
    await settle();
    assert.equal(posts()[0].path, `/api/v1/admin/campaigns/${item(1).id}/pause`);
    assert.deepEqual(posts()[0].body, { reason: 'Complaint from a callee' });
    assert.equal(find('[role="dialog"]') === null, true);
    assert.match(find('.success-banner').textContent, /"Campaign 1" was paused\. 2 live calls are still ending\./);
    assert.equal(text().includes(item(1).id), false, 'the raw campaign id is not shown');
    assert.equal(reads().length, before + 1);
});

test('stop: never says that no call is live now, because the list can be old; a refusal keeps the dialog open with the server message', async () => {
    write = () => response({ detail: 'Campaign cannot be stopped now' }, 409);
    await draw([item(1, { live_calls: 0 })]);
    await press('Stop Campaign 1');
    assert.match(find('.modal-message').textContent, /Any live call will be cut off now \(0 when this list was loaded\)\./);
    await type('Customer asked');
    await click('Stop campaign');
    assert.equal(posts()[0].path, `/api/v1/admin/campaigns/${item(1).id}/stop`);
    assert.match(find('[role="alert"]').textContent, /Campaign cannot be stopped now/);
    assert.equal(button('Stop campaign').disabled, false);
});

test('an answer without a clear result never says that the calls ended', async () => {
    write = () => response({ message: 'x', termination_summary: { status: 'lookup_failed' } });
    await draw([item(1)]);
    await press('Stop Campaign 1');
    await type('Customer asked');
    await click('Stop campaign');
    await settle();
    assert.match(find('.success-banner').textContent, /Live calls could not be checked\. Some may still be ending\./);
});

test('a double click sends one request; Escape closes and focus returns to the row button', async () => {
    const gate = deferred();
    write = () => gate.promise;
    await draw([item(1)]);
    const opener = find('button[aria-label="Stop Campaign 1"]');
    opener.focus();
    await press('Stop Campaign 1');
    await act(async () => document.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
    assert.equal(find('[role="dialog"]') === null, true);
    assert.equal(document.activeElement === opener, true);
    await press('Stop Campaign 1');
    await type('Customer asked');
    await act(async () => { const confirm = button('Stop campaign'); confirm.click(); confirm.click(); });
    assert.equal(posts().length, 1);
    await act(async () => gate.resolve(response({ message: 'x', termination_summary: { status: 'confirmed' } })));
    await settle();
    assert.match(text(), /"Campaign 1" was stopped\. All live calls were ended\./);
});
