// Staff list partners and read and save their limits (GET /admin/partners, GET/PUT /admin/partners/{account}/limits).
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { build } from 'esbuild';
import { act, deferred, dom, el, render, response, settle, state, text } from './bh-harness.mjs';
import { field, press, refusal, type, writes } from './ops-harness.mjs';

const bundle = await build({
    stdin: {
        contents: `
            export { PartnersPage } from './src/pages/PartnersPage';
            export { AuthProvider } from './src/lib/auth';
            export { ADMIN_ROUTES, canAccessAdminRoute } from './src/lib/admin-routes';
            export { MemoryRouter } from 'react-router-dom';
        `,
        resolveDir: fileURLToPath(new URL('..', import.meta.url)), loader: 'ts',
    },
    bundle: true, write: false, platform: 'node', format: 'cjs', packages: 'external',
    define: { 'import.meta.env': '{}' }, jsx: 'automatic', loader: { '.css': 'empty' },
});
const loaded = { exports: {} };
new Function('require', 'module', 'exports', bundle.outputFiles[0].text)(createRequire(import.meta.url), loaded, loaded.exports);
const P = loaded.exports;

const ACCOUNT = '60000000-0000-4000-8000-000000000002';
const partner = { id: '60000000-0000-4000-8000-000000000001', account_id: ACCOUNT, name: 'Acme Resellers', status: 'pending_deletion',
    suspended_at: null, tenant_count: 3, updated_at: null };
const sent = { max_tenants: 12, aggregate_calls_per_minute: 30, aggregate_calls_per_hour: 300, aggregate_calls_per_day: 3000,
    aggregate_concurrent_calls: 8, revenue_share_percent: '25.00', min_billing_amount: '100.0000', max_billing_amount: null,
    feature_whitelist: ['a'], feature_blacklist: [], fraud_detection_sensitivity: 40, is_active: true };
const own = { ...sent, id: 'row-1', partner_id: ACCOUNT, partner_name: 'Acme Resellers', current_tenant_count: 0 };
const LIMITS = `/admin/partners/${ACCOUNT}/limits`;
const path = (request) => request.path.replace('/api/v1', '');

async function open({ items = [partner], total = items.length, limits = own, write } = {}) {
    state.route = (request) => {
        const url = new URL(`https://x.invalid${path(request)}`);
        if (url.pathname === '/auth/me') return response({ id: 'a', email: 'a@example.invalid', name: 'A', role: 'platform_admin', tenant_id: null });
        if (request.method !== 'GET') return write(request);
        if (url.pathname === '/admin/partners') return response({ items, total, page: Number(url.searchParams.get('page')), page_size: 20 });
        if (url.pathname === LIMITS) return response(limits);
        return response([]);
    };
    await render(el(P.AuthProvider, null, el(P.MemoryRouter, null, el(P.PartnersPage))));
    await settle(30);
}
const dialog = () => state.host.querySelector('[role="dialog"]');
const save = () => [...dialog().querySelectorAll('button')].find((node) => node.textContent.trim() === 'Save partner limits');
const escape = () => act(async () => { document.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape' })); });
/** The dialog's inputs are tied to their labels by id. */
const limit = (name) => state.host.querySelector(`#partner-limit-aggregate_${name === 'concurrent' ? 'concurrent_calls' : `calls_per_${name}`}`);

test('the menu entry is for platform staff, after Tenants', () => {
    const ids = P.ADMIN_ROUTES.map((route) => route.id);
    assert.equal(ids[ids.indexOf('tenants') + 1], 'partners');
    assert.equal(P.canAccessAdminRoute('/partners', 'platform_admin'), true);
    assert.equal(P.canAccessAdminRoute('/partners', 'partner_admin'), false);
});

test('no partners is said plainly', async () => {
    await open({ items: [] });
    assert.match(text(), /There are no partners\./);
});

test('rows show the status in words and the workspaces; search and paging ask the server', async () => {
    await open({ total: 45 });
    assert.match(text(), /Acme Resellers/);
    assert.match(text(), /Waiting to be deleted/);
    assert.match(text(), /Page 1 of 3/);
    const asked = () => state.requests.map(path).filter((value) => value.startsWith('/admin/partners?')).at(-1);
    await press('Next page');
    assert.equal(asked(), '/admin/partners?page=2&page_size=20');
    await type(field('Search partners'), ' acme ');
    await press('Search');
    assert.equal(asked(), '/admin/partners?q=acme&page=1&page_size=20');
});

test('limits are read for the partner workspace; a save sends every field once with the edits', async () => {
    const gate = deferred();
    await open({ write: () => gate.promise });
    await press('Limits');
    assert.match(dialog().textContent, /This partner has own limits\./);
    assert.match(dialog().textContent, /At a limit, calls wait and go out later\. Nothing is lost\./);
    assert.equal(save().disabled, true);
    await type(limit('concurrent'), '5');
    await type(limit('day'), '4000');
    await act(async () => { const node = save(); node.click(); node.click(); });
    assert.equal(writes().length, 1);
    assert.deepEqual([writes()[0].method, path(writes()[0])], ['PUT', LIMITS]);
    assert.deepEqual(writes()[0].body, { ...sent, aggregate_concurrent_calls: 5, aggregate_calls_per_day: 4000 });
    await escape();
    assert.notEqual(dialog(), null, 'a save under way cannot be closed');
    await act(async () => gate.resolve(response(own)));
    await settle();
    assert.equal(dialog(), null);
    assert.match(text(), /Limits saved for Acme Resellers\./);
});

test('wrong numbers are explained next to the field; Escape closes; standard limits are named', async () => {
    await open({ limits: { ...sent, partner_id: ACCOUNT, is_default: true } });
    await press('Limits');
    assert.match(dialog().textContent, /Standard limits\./);
    await type(limit('hour'), '29');
    assert.match(dialog().textContent, /Cannot be below calls per minute\./);
    assert.equal(save().disabled, true);
    await type(limit('hour'), '300');
    await type(limit('day'), '299');
    assert.match(dialog().textContent, /Cannot be below calls per hour\./);
    await type(limit('day'), '0');
    assert.equal(save().disabled, true);
    await escape();
    assert.equal(dialog(), null);
    assert.equal(writes().length, 0);
});

test("a refusal keeps the dialog and shows the server's sentence", async () => {
    await open({ write: () => refusal('No partner has this workspace.', 404) });
    await press('Limits');
    await type(limit('concurrent'), '9');
    await press('Save partner limits');
    assert.match(dialog().querySelector('[role="alert"]').textContent, /No partner has this workspace\./);
    assert.equal(limit('concurrent').value, '9');
});
