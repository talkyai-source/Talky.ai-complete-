// "Do not call": the operator list at /admin/dnc (call_limits.py).
import assert from 'node:assert/strict';
import test from 'node:test';
import { act, deferred, response, settle, state, text } from './bh-harness.mjs';
import { TENANT, P, confirm, dialog, draw, field, path, press, refusal, type, writes } from './ops-harness.mjs';

const entry = (id, number, extra = {}) => ({ id, phone_number: number, normalized_number: number, source: 'caller_opt_out',
    reason: 'asked on a call', expires_at: null, created_at: '2026-12-01T10:00:00+00:00', ...extra });
const shared = entry('10000000-0000-4000-8000-000000000001', '+442071111111');
const own = entry('10000000-0000-4000-8000-000000000002', '+442072222222', { source: 'manual_admin' });
const answers = (write) => (request, url) => {
    if (request.method !== 'GET') return write?.(request);
    if (url.pathname === '/admin/dnc') return response(url.searchParams.get('tenant_id') ? [shared, own] : [shared]);
};

test('menu: the six staff pages are platform only', () => {
    for (const [id, label] of [['do-not-call', 'Do not call'], ['safety', 'Safety'], ['emergency-access', 'Emergency access'],
        ['stored-keys', 'Stored keys'], ['data-requests', 'Data requests'], ['audit-log', 'Audit log']]) {
        assert.deepEqual({ ...P.ADMIN_ROUTES.find((rule) => rule.id === id) }, { id, label, path: `/${id}`, platformOnly: true });
        assert.equal(P.canAccessAdminRoute(`/${id}`, 'platform_admin'), true);
        for (const role of ['partner_admin', 'tenant_admin', 'user']) assert.equal(P.canAccessAdminRoute(`/${id}`, role), false, `${id} ${role}`);
    }
});

test('lists the numbers and says which list each is on; the search and workspace reach the server', async () => {
    await draw('DoNotCallPage', answers());
    assert.match(text(), /\+442071111111/); assert.match(text(), /Everyone/); assert.match(text(), /The person asked not to be called/);
    assert.equal(state.requests.some((r) => path(r) === '/admin/dnc?limit=200'), true);
    await type(field('Workspace') ?? '[aria-label="Workspace"]', TENANT);
    await settle(30);
    const rows = [...state.host.querySelectorAll('tbody tr')].map((row) => row.textContent);
    assert.match(rows[0], /Everyone/); assert.match(rows[1], /This workspace/);
    await type(field('Search by number'), '020 72');
    await settle(400);
    assert.equal(state.requests.some((r) => path(r) === `/admin/dnc?tenant_id=${TENANT}&phone_number=02072&limit=200`), true);
});

test('a block that has ended says that the number can be called again', async () => {
    const past = entry('10000000-0000-4000-8000-000000000003', '+442074444444', { expires_at: '2026-01-01T00:00:00+00:00' });
    const later = entry('10000000-0000-4000-8000-000000000004', '+442075555555', { expires_at: '2999-01-01T00:00:00+00:00' });
    await draw('DoNotCallPage', () => response([past, later]));
    const rows = [...state.host.querySelectorAll('tbody tr')].map((row) => row.textContent);
    assert.match(rows[0], /Ended .*This number can be called again\./);
    assert.doesNotMatch(rows[1], /Ended/);
});

test('a number without its country code is not sent, and a refused form says why', async () => {
    await draw('DoNotCallPage', answers(() => response({ error: { code: 'validation_error', message: 'Request payload failed validation',
        details: [{ msg: 'Value error, This number is too short' }] } }, 422)));
    await type(field('Phone number'), '2079460000');
    const add = () => [...state.host.querySelectorAll('button')].find((node) => node.textContent === 'Add number');
    assert.equal(add().disabled, true);
    await type(field('Phone number'), '+442079460000');
    await press('Add number');
    await confirm('Block number');
    assert.match(dialog().textContent, /Request payload failed validation: This number is too short/);
});

test('removing asks first, warns it can be called again, and a double click sends one request', async () => {
    const pending = deferred();
    await draw('DoNotCallPage', answers(() => pending.promise));
    await press('Remove +442071111111');
    assert.match(dialog().textContent, /can be called again by every workspace/);
    assert.equal(writes().length, 0, 'nothing sent before confirming');
    const button = [...dialog().querySelectorAll('button')].find((node) => node.textContent === 'Remove');
    await act(async () => { button.click(); button.click(); });
    assert.deepEqual(writes().map((r) => [r.method, path(r)]), [['DELETE', `/admin/dnc/${shared.id}`]]);
    await act(async () => pending.resolve(new Response(null, { status: 204 })));
    await settle(30);
    assert.equal(dialog(), null);
    assert.match(text(), /Done: Remove this number\./);
});

test('adding sends the number, source and note to the chosen workspace; a refusal shows the message', async () => {
    await draw('DoNotCallPage', answers(() => refusal('DNC is locked for this workspace')));
    await type('[aria-label="Workspace"]', TENANT);
    await type(field('Phone number'), ' +442073333333 ');
    await type(field('Why'), 'regulator_complaint');
    await type(field('Note'), 'letter received');
    await press('Add number');
    assert.match(dialog().textContent, /\+442073333333 will not be called by the workspace chosen above/);
    await confirm('Block number');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['POST', `/admin/dnc?tenant_id=${TENANT}`,
        { phone_number: '+442073333333', source: 'regulator_complaint', reason: 'letter received' }]]);
    assert.match(dialog().textContent, /DNC is locked for this workspace/);
});

test('loading and empty states', async () => {
    const pending = deferred();
    await draw('DoNotCallPage', () => pending.promise.then(() => response([])));
    assert.match(text(), /Loading the list/);
    await act(async () => pending.resolve());
    await settle(30);
    assert.match(text(), /No numbers match\./);
});

test('a refused read says there is no permission and shows the server message', async () => {
    await draw('DoNotCallPage', () => refusal('Platform admin access required'));
    assert.match(text(), /You do not have permission to see the list\. The server said: Platform admin access required/);
});
