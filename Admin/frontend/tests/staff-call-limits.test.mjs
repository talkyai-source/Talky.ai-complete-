// Staff read and change a customer's call limits (GET/PUT /admin/tenants/{id}/call-limits, POST .../standard).
import assert from 'node:assert/strict';
import test from 'node:test';
import { C, act, dom, el, find, render, response, click, button, settle, state, text, deferred } from './bh-harness.mjs';

const ID = '10000000-0000-4000-8000-000000000001';
const PATH = `/api/v1/admin/tenants/${ID}/call-limits`;
const tenant = { id: ID, business_name: 'Acme Ltd', plan_id: 'basic', plan_name: 'Basic', minutes_used: 1, minutes_allocated: 100,
    status: 'active', user_count: 1, campaign_count: 0, max_concurrent_calls: 2, created_at: null, updated_at: '2026-10-21T00:00:00Z' };
const sent = {
    calls_per_minute: 7, calls_per_hour: 70, calls_per_day: 700, max_concurrent_calls: 2, max_queue_size: 9,
    monthly_minutes_allocated: 11, monthly_minutes_used: 3, monthly_spend_cap: null, monthly_spend_used: '1.5000',
    max_call_duration_seconds: 3600, min_call_interval_seconds: 30, allowed_country_codes: [], blocked_country_codes: [],
    blocked_prefixes: [], features_enabled: { a: true }, features_disabled: {}, respect_business_hours: false,
    business_hours_start: null, business_hours_end: null, business_hours_timezone: 'UTC', is_active: true,
};
const own = { ...sent, id: 'row-1', tenant_id: ID, effective_from: '2026-01-01T00:00:00Z', effective_until: null,
    created_at: '2026-01-01T00:00:00Z', updated_at: '2026-01-01T00:00:00Z' };
const standard = { ...sent, tenant_id: ID, is_default: true };
let current, write;
const writes = () => state.requests.filter((request) => request.method !== 'GET');
const table = () => el(C.TenantsTable, { tenants: [tenant], loading: false, onRefresh() {}, searchTerm: '', onSearchChange() {}, statusFilter: '', onStatusFilterChange() {} });
const open = async () => {
    state.route = (request) => request.method !== 'GET' ? write(request) : request.path === PATH ? response(current) : response([]);
    await render(table());
    await act(async () => find('.action-menu-btn').click());
    await click('Call limits');
    await settle();
};
const type = async (selector, value) => {
    await act(async () => {
        const node = find(selector);
        const proto = node.tagName === 'TEXTAREA' ? dom.window.HTMLTextAreaElement : dom.window.HTMLInputElement;
        Object.getOwnPropertyDescriptor(proto.prototype, 'value').set.call(node, value);
        node.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
    });
};

test('standard limits are named; only applied limits are shown; nothing is sent before Save', async () => {
    current = standard;
    await open();
    const dialog = find('[role="dialog"]').textContent;
    assert.match(dialog, /Standard limits\. The plan allows 2 calls at once\./);
    assert.match(dialog, /Monthly spending limit \(US dollars\)/);
    assert.match(dialog, /Calls per minute.*Calls per hour.*Calls per day/s);
    assert.match(dialog, /At a limit, calls wait and go out later\. Nothing is lost\./);
    assert.doesNotMatch(dialog, /queue|interval/i);
    assert.equal(dialog.includes('Use standard limits'), false);
    assert.equal(find('#call-limit-minutes').value, '60');
    assert.equal(button('Save call limits').disabled, true);
    await type('#call-limit-calls', '1001');
    assert.equal(button('Save call limits').disabled, true);
    await type('#call-limit-calls', '2');
    await type('#call-limit-minutes', '241');
    assert.equal(button('Save call limits').disabled, true);
    assert.equal(writes().length, 0);
});

test('save sends every field once, with only the edited ones changed', async () => {
    current = own;
    const gate = deferred();
    write = () => gate.promise;
    await open();
    assert.match(text(), /This customer has own limits\./);
    await type('#call-limit-minutes', '10');
    await type('#call-limit-spend', '25.5');
    await type('#call-limit-blocked', 'gb, us,');
    await type('#call-limit-prefixes', '+1900');
    await act(async () => find('input[type="checkbox"]').click());
    await type('#call-limit-from', '09:00');
    await type('#call-limit-to', '17:30');
    await type('#call-limit-zone', 'Europe/London');
    await act(async () => { const save = button('Save call limits'); save.click(); save.click(); });
    assert.equal(writes().length, 1);
    assert.deepEqual([writes()[0].method, writes()[0].path], ['PUT', PATH]);
    assert.deepEqual(writes()[0].body, { ...sent, max_call_duration_seconds: 600, monthly_spend_cap: 25.5,
        blocked_country_codes: ['GB', 'US'], blocked_prefixes: ['+1900'], respect_business_hours: true,
        business_hours_start: '09:00', business_hours_end: '17:30', business_hours_timezone: 'Europe/London' });
    await act(async () => gate.resolve(response(own)));
    await settle();
    assert.equal(find('[role="dialog"]') === null, true);
    assert.match(find('.success-banner').textContent, /Call limits saved for Acme Ltd\./);
});

test('a refusal keeps the dialog and the typed values, with the server message', async () => {
    current = own;
    write = () => response({ error: { code: 'validation_error', message: 'Request is not valid', details: [{ msg: 'Value error, Use a supported two-letter country code' }] } }, 422);
    await open();
    await type('#call-limit-allowed', 'zz');
    await click('Save call limits');
    await settle();
    assert.match(find('[role="alert"]').textContent, /Use a supported two-letter country code/);
    assert.equal(find('#call-limit-allowed').value, 'zz');
    assert.equal(button('Save call limits').disabled, false);
});

test('standard limits: asks for a reason, sends it once', async () => {
    current = own;
    const gate = deferred();
    write = () => gate.promise;
    await open();
    await click('Use standard limits');
    const question = () => find('.modal-backdrop');
    const confirm = () => [...question().querySelectorAll('button')].find((node) => node.textContent.trim() === 'Use standard limits');
    assert.equal(confirm().disabled, true);
    assert.equal(writes().length, 0);
    await type('.modal-backdrop textarea', ' Agreed by email ');
    await act(async () => { const node = confirm(); node.click(); node.click(); });
    assert.equal(writes().length, 1);
    assert.deepEqual([writes()[0].method, writes()[0].path, writes()[0].body], ['POST', `${PATH}/standard`, { reason: 'Agreed by email' }]);
    await act(async () => gate.resolve(response({ changed: true })));
    await settle();
    assert.equal(find('[role="dialog"]') === null, true);
    assert.match(text(), /Acme Ltd now has the standard call limits\./);
});

test('calls per minute, hour and day: bounds and order are explained, and a save sends them', async () => {
    current = own;
    write = () => response(own);
    await open();
    assert.deepEqual(['perMinute', 'perHour', 'perDay'].map((name) => find(`#call-limit-${name}`).value), ['7', '70', '700']);
    await type('#call-limit-perHour', '6');
    assert.match(text(), /Cannot be below calls per minute\./);
    assert.equal(find('#call-limit-perHour').getAttribute('aria-invalid'), 'true');
    assert.equal(button('Save call limits').disabled, true);
    await type('#call-limit-perHour', '701');
    assert.match(text(), /Cannot be below calls per hour\./);
    assert.equal(button('Save call limits').disabled, true);
    await type('#call-limit-perHour', '70');
    for (const [name, tooMany] of [['perMinute', '10001'], ['perHour', '100001'], ['perDay', '1000001']]) {
        const before = find(`#call-limit-${name}`).value;
        await type(`#call-limit-${name}`, tooMany);
        assert.equal(button('Save call limits').disabled, true, name);
        await type(`#call-limit-${name}`, before);
    }
    await type('#call-limit-perDay', '900');
    await click('Save call limits');
    await settle();
    assert.deepEqual(writes()[0].body, { ...sent, calls_per_day: 900 });
});
