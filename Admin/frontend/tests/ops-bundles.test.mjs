// Plans page: adding and editing minute bundles through /admin/billing/packages.
import assert from 'node:assert/strict';
import test from 'node:test';
import { response, state, text } from './bh-harness.mjs';
import { confirm, dialog, draw, field, path, press, refusal, type, writes } from './ops-harness.mjs';

const bundle = { code: 'starter_100', name: 'Starter 100', minutes: 100, price_cents: 1250, currency: 'USD', audience: 'payg', is_active: true, sort_order: 1 };
const answers = (write) => (request, url) => {
    if (request.method !== 'GET') return write?.(request);
    if (url.pathname === '/billing/plans') return response([]);
    if (url.pathname === '/admin/billing/packages') return response({ items: [bundle] });
};

test('editing shows the old and new price and sends only what changed', async () => {
    await draw('PlansPage', answers(() => response({ ...bundle, price_cents: 1500 })));
    await press('Edit Starter 100');
    await press('Save changes');
    assert.match(text(), /Nothing has changed\./); assert.equal(dialog(), null);
    await type('input[name="price"]', '15');
    await press('Save changes');
    assert.match(dialog().textContent, /Old price: \$12\.50\. New price: \$15\.00\..*new purchases only/);
    assert.equal(writes().length, 0);
    await confirm('Save bundle');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['PATCH', '/admin/billing/packages/starter_100', { price_cents: 1500 }]]);
    assert.ok(state.requests.filter((r) => path(r) === '/admin/billing/packages').length > 1, 'read again');
});

test('adding sends every field; the server refusal is shown', async () => {
    await draw('PlansPage', answers(() => refusal('A bundle with this code already exists.', 409)));
    await press('Add bundle');
    await type(field('Code'), 'big_1000');
    await type(field('Name'), 'Big 1000');
    await type(field('Minutes'), '1000');
    await type('input[name="price"]', '99.999');
    await press('Add bundle', state.host.querySelector('form'));
    assert.match(text(), /Enter a price above zero/);
    await type('input[name="price"]', '99.90');
    await press('Add bundle', state.host.querySelector('form'));
    assert.match(dialog().textContent, /1000 minutes for \$99\.90.*new purchases only/);
    await confirm('Add bundle');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['POST', '/admin/billing/packages', {
        code: 'big_1000', currency: 'USD', audience: 'payg', name: 'Big 1000', minutes: 1000, price_cents: 9990, is_active: true, sort_order: 0,
    }]]);
    assert.match(dialog().textContent, /A bundle with this code already exists\./);
});
