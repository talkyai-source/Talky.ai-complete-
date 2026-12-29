import assert from 'node:assert/strict';
import test from 'node:test';
import { C, act, dom, el, find, click, render, response, settle, state, text } from './bh-harness.mjs';
import { isLicenseReview, isLicenseSearch, observedCost } from '../src/lib/appsumo-review.ts';

const primary = '20000000-0000-4000-8000-000000000001';
const other = '20000000-0000-4000-8000-000000000002';
const operator = { id: 'operator', email: 'admin@example.invalid', name: 'Example', role: 'platform_admin', tenant_id: null };
const begin = '2026-10-01T12:00:00Z', end = '2026-11-01T12:00:00Z';
const terms = { version: 'pilot-1', tier: 1, partner_plan_name: 'Sample', bound_at: begin };
const costs = { starts_at: begin, ends_at: end, observed_events: 2, priced_events: 1,
    assigned: { statements: 1, lines: 2, calls: 1, subtotal_usd: '0.002949003' },
    known_subtotal_usd: '0.002001', linked_calls: 1, coverage: 'partial' };
const event = { event_kind: 'bind', result: 'applied', actor_id: primary, refund: false,
    occurred_at: begin, recorded_at: begin, version: terms.version };
const data = {
    enabled: true, tenant_id: primary, workspace: 'Sample workspace', status: 'active',
    license: { ...terms, purchased_at: begin, state: 'active', paid_resumed_at: null },
    current: { ...terms, minutes: 20, agents: 2, users: 2, campaigns: 4, concurrent_calls: 2, allow_topups: true },
    usage: { used_minutes: 6, purchased_minutes_left: 7, included_minutes_left: 14, remaining_minutes: 21 },
    window_start: begin, renews_at: end, movements: [{ kind: 'topup', entries: 1, minutes: 7 }],
    history: [event], next_offset: null, costs,
};
const reads = () => state.requests.filter(req => req.path.includes('/billing/appsumo/'));

async function draw(get = () => response(data), enabled = true) {
    state.route = request => {
        if (request.path.endsWith('/auth/me')) return response(operator);
        if (request.path.endsWith('/billing/config')) return response({ billing_mode: 'test', appsumo_review_enabled: enabled });
        if (request.path.startsWith('/api/v1/admin/tenants')) return response([
            { id: primary, business_name: 'Studio A' }, { id: other, business_name: 'Studio B' },
        ]);
        if (request.path.startsWith('/api/v1/admin/billing/appsumo/')) return get(request);
        if (request.path.endsWith('/billing/payment-reviews')) return response({ items: [], truncated: false, limit: 100 });
        return response({ detail: 'Unused by this test' }, 503);
    };
    await render(el(C.AuthProvider, null, el(C.MemoryRouter, { initialEntries: ['/payments'] },
        el(C.AdminRouteGuard, { allowedRoles: ['platform_admin', 'super_admin'] }, el(C.PaymentsPage)))));
    await settle(65);
}
async function select(value) {
    await act(async () => {
        const field = find('select[aria-label="License workspace"]');
        assert.ok(field);
        field.value = value;
        field.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
    });
    await settle(40);
}

test('incomplete, cross-workspace or inflated evidence cannot be presented as a valid report', () => {
    assert.equal(isLicenseReview(data, primary, 0), true);
    assert.equal(isLicenseReview(data, other, 0), false);
    for (const changes of [
        { enabled: false }, { current: null }, { license: null }, { status: 'paused' }, { renews_at: begin },
        { usage: { ...data.usage, remaining_minutes: 9 } }, { current: { ...data.current, users: null } },
        { history: [{ ...event, refund: true }] }, { history: [{ ...event, actor_id: 'operator@example.invalid' }] },
        { movements: [{ kind: 'untrusted', entries: 1, minutes: 6 }] },
        { next_offset: 25 }, { history: Array(26).fill(event) },
        { costs: { ...costs, priced_events: 3 } }, { costs: { ...costs, coverage: 'complete' } },
        { costs: { ...costs, known_subtotal_usd: 'NaN' } }, { costs: { ...costs, priced_events: 0 } },
    ]) assert.equal(isLicenseReview({ ...data, ...changes }, primary, 0), false, JSON.stringify(changes));
    assert.equal(observedCost(costs), '0.002001 USD');
    const absent = { ...costs, known_subtotal_usd: null, coverage: 'unavailable', priced_events: 0 };
    assert.equal(isLicenseReview({ ...data, costs: absent }, primary, 0), true);
    assert.equal(observedCost(absent), 'Unavailable');
});

test('supplier subtotals require positive bounded decimal text and consistent evidence counts', () => {
    for (const bad of [
        { lines: null }, { statements: -1 }, { statements: 3 }, { lines: 0 }, { calls: 3 }, { calls: 1.1 },
        ...['0.00', '1.2345678910', '1e4', '3.40 USD', '00.15', '-1', null, 0.2].map(subtotal_usd => ({ subtotal_usd })),
    ]) {
        const assigned = { ...costs.assigned, ...bad };
        assert.equal(isLicenseReview({ ...data, costs: { ...costs, assigned } }, primary, 0), false);
    }
    for (const assigned of [undefined, null, { ...costs.assigned, subtotal_usd: '0.000000001' }]) {
        assert.equal(isLicenseReview({ ...data, costs: { ...costs, assigned } }, primary, 0), true);
    }
});

test('no automatic tenant reads, no payments or mutations, and a new tenant hides the previous report', async () => {
    await draw();
    assert.equal(reads().length, 0);
    await click('Review workspace');
    await settle();
    assert.equal(reads().length, 0);
    await select(primary);
    assert.equal(reads().length, 1);
    assert.equal(reads()[0].method, 'GET');
    assert.equal(reads()[0].path, '/api/v1/admin/billing/appsumo/' + primary + '?offset=0');
    assert.match(text(), /Sample workspace/);
    assert.match(text(), /0\.002001 USD/);
    assert.match(text(), /0\.002949003 USD/);
    assert.match(text(), /2 lines from 1 statement/);
    assert.match(text(), /Keep the amounts separate/);
    assert.match(text(), /Coverage is partial/);
    assert.match(text(), /Purchased minutes left7/);
    assert.match(text(), /Linked/);
    await select(other);
    assert.match(text(), /License records could not be verified/);
    assert.doesNotMatch(text(), /Sample workspace|0\.002001|0\.002949003/);
    await click('Close review');
    assert.equal(find('select[aria-label="License workspace"]'), null);
    assert.equal(reads().every(req => req.method === 'GET'), true);
});

test('a paused license and a real refund are distinguished from unpriced usage', async () => {
    await draw(() => response({
        ...data, status: 'paused', license: { ...data.license, state: 'deactivated' },
        current: null, usage: { ...data.usage, included_minutes_left: 0, remaining_minutes: 7 },
        window_start: null, renews_at: null,
        costs: { ...costs, assigned: null, priced_events: 0, known_subtotal_usd: null, coverage: 'unavailable' },
        history: [{ ...event, event_kind: 'deactivate', actor_id: null, refund: true }],
    }));
    await click('Review workspace');
    await settle();
    await select(primary);
    assert.match(text(), /Calling is paused/);
    assert.match(text(), /Refunded/);
    assert.match(text(), /Coverage is unavailable/);
    assert.match(text(), /Total cost is unknown/);
    assert.doesNotMatch(text(), /0\.002001 USD/);
});

test('the disabled feature adds no new controls or reads for the ordinary payments page', async () => {
    await draw(undefined, false);
    assert.doesNotMatch(text(), /AppSumo licenses|Review workspace/);
    assert.equal(reads().length, 0);
});

test('history moves one page at a time and a failed page has a working retry', async () => {
    let attempts = 0;
    await draw(({ path }) => {
        if (path.endsWith('?offset=0')) return response({ ...data, history: Array(25).fill(event), next_offset: 25 });
        if (++attempts === 1) return response({ detail: 'Busy' }, 503);
        return response({ ...data, history: [{ ...event, event_kind: 'purchase', actor_id: null }] });
    });
    await click('Review workspace');
    await settle();
    await select(primary);
    assert.equal(find('table[aria-label="License events"]').tBodies[0].rows.length, 25);
    await click('Older events');
    await settle();
    assert.match(text(), /License records could not be verified/);
    assert.equal(find('table[aria-label="License events"]'), null);
    await click('Retry');
    await settle();
    assert.match(text(), /Purchasedpilot-1/);
    await click('Newer events');
    await settle();
    assert.equal(find('table[aria-label="License events"]').tBodies[0].rows.length, 25);
    assert.deepEqual(reads().map(req => req.path.split('?')[1]), ['offset=0', 'offset=25', 'offset=25', 'offset=0']);
});

test('a delayed report cannot overwrite a different workspace selection', async () => {
    let finish;
    const delayed = new Promise(resolve => { finish = resolve; });
    await draw(({ path }) => path.includes(primary) ? delayed : response({ ...data, tenant_id: other, workspace: 'Other workspace' }));
    await click('Review workspace');
    await settle();
    await select(primary);
    assert.match(text(), /Checking license records/);
    await select(other);
    assert.match(text(), /Other workspace/);
    await act(async () => { finish(response(data)); });
    await settle();
    assert.match(text(), /Other workspace/);
    assert.doesNotMatch(text(), /Sample workspace/);
    assert.equal(reads().length, 2);
});

const match = { state: 'active', replaced: false, refunded: false, tier: 1, partner_plan_name: 'Sample',
    purchased_at: begin, tenant_id: primary, workspace: 'Sample workspace' };
const sample = '30000000-0000-4000-8000-000000000003';

async function findLicense(value, answer) {
    await draw(request => request.path.endsWith('/lookup') ? answer : response(data));
    await click('Review workspace');
    await settle();
    await act(async () => {
        const field = find('#license-search');
        field.value = value;
        field.form.dispatchEvent(new dom.window.Event('submit', { bubbles: true, cancelable: true }));
    });
    await settle(40);
}
const lookups = () => reads().filter(req => req.path.endsWith('/lookup'));

test('a key leads support to its workspace and stays out of the address and the page', async () => {
    await findLicense(` ${sample} `, response({ enabled: true, match }));
    assert.equal(lookups().length, 1);
    assert.equal(lookups()[0].method, 'POST');
    assert.equal(lookups()[0].path, '/api/v1/admin/billing/appsumo/lookup');
    assert.match(JSON.stringify(lookups()[0]), new RegExp(sample));
    assert.match(text(), /Linked to Sample workspace/);
    assert.match(text(), /Each search is recorded with your account/);
    assert.equal(find('#license-search').value, '');
    assert.doesNotMatch(state.host.innerHTML, new RegExp(sample));
    await click('Open license record');
    await settle(40);
    assert.equal(reads().at(-1).path, '/api/v1/admin/billing/appsumo/' + primary + '?offset=0');
    assert.match(text(), /License history/);
});

for (const [name, answer, expected] of [
    ['no match', { enabled: true, match: null }, /No license matches this key or code/],
    ['not linked', { enabled: true, match: { ...match, tenant_id: null, workspace: null } }, /Not linked to a workspace yet/],
    ['refund and replacement', { enabled: true, match: { ...match, state: 'deactivated', refunded: true, replaced: true } },
        /Refunded.*replaced by a newer one/],
]) test(`support sees the plain outcome: ${name}`, async () => {
    await findLicense(sample, response(answer));
    assert.match(text(), expected);
    assert.doesNotMatch(text(), /could not be completed/);
});

for (const [name, answer, expected] of [
    ['malformed key', () => response({ detail: 'x' }, 422), /Enter the full license key or code/],
    ['server failure', () => response({ detail: 'private-detail' }, 503), /could not be completed/],
    ['connection off', () => response({ enabled: false }), /could not be completed/],
    ['inconsistent answer', () => response({ enabled: true, match: { ...match, workspace: null } }), /could not be completed/],
]) test(`a search without a valid answer is never shown as no license: ${name}`, async () => {
    await findLicense(sample, answer());
    assert.match(text(), expected);
    assert.doesNotMatch(text(), /No license matches|private-detail/);
});

test('a match must agree with itself before support can act on it', () => {
    assert.equal(isLicenseSearch({ enabled: true, match }), true);
    assert.equal(isLicenseSearch({ enabled: true, match: null }), true);
    for (const wrong of [{ state: 'inactive' }, { refunded: true }, { tenant_id: 'x' }, { tier: 0 }, { tenant_id: null }])
        assert.equal(isLicenseSearch({ enabled: true, match: { ...match, ...wrong } }), false, JSON.stringify(wrong));
    assert.equal(isLicenseSearch({ enabled: true }), false);
});
