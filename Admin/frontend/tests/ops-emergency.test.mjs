// "Emergency access": /admin/emergency (emergency_access.py).
import assert from 'node:assert/strict';
import test from 'node:test';
import { response, state, text } from './bh-harness.mjs';
import { confirm, dialog, draw, field, html, path, press, reason, refusal, type, writes } from './ops-harness.mjs';

const ID = '60000000-0000-4000-8000-000000000001';
const summary = { request_id: ID, requestor_id: '70000000-0000-4000-8000-000000000001', scenario: 'security_incident', status: 'pending',
    justification: 'Investigating a live account takeover.', requested_access: ['users:read'], created_at: '2026-12-30T01:00:00+00:00', approvals: 0, approvers_required: 2 };
const detail = (extra = {}) => ({ request_id: ID, requestor_id: summary.requestor_id, scenario: 'security_incident',
    justification: 'Investigating a live account takeover.', requested_access: ['users:read'], status: 'pending', approvals: [],
    approvers_required: 2, created_at: summary.created_at, approved_at: null, expires_at: '2026-12-30T02:00:00+00:00',
    session_created_at: null, session_terminated_at: null, actions_taken: [], reviewed_at: null, review_notes: null, ...extra });
const answers = ({ one = () => response(detail()), write } = {}) => (request, url) => {
    if (request.method !== 'GET') return write?.(request);
    if (url.pathname === '/admin/emergency/requests') return response({ requests: [summary] });
    if (url.pathname === `/admin/emergency/${ID}`) return one();
};

test('an approver who may not read the details can still approve; the code is cleared and a refusal shown', async () => {
    await draw('EmergencyAccessPage', answers({ one: () => refusal('Cannot view this request'), write: () => refusal('The approval was refused.', 400) }));
    assert.match(text(), /Security incident/); assert.match(text(), /0 of 2/);
    await press('Open');
    assert.match(text(), /Cannot view this request/);
    await type('input[name="code"]', '123456');
    await press('Approve');
    assert.match(dialog().textContent, /You cannot read the reason here/);
    assert.equal(writes().length, 0);
    await confirm('Approve');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]),
        [['POST', `/admin/emergency/${ID}/approve`, { method: 'totp', verification_code: '123456' }]]);
    assert.match(dialog().textContent, /The approval was refused\./);
    assert.equal(html().includes('123456'), false, 'the code is not left on the page');
    assert.equal([...dialog().querySelectorAll('button')].find((node) => node.textContent === 'Approve').disabled, true);
});

test('the reason is in the list; all requests can be shown, and an unused approval can be withdrawn', async () => {
    const asked = [];
    await draw('EmergencyAccessPage', (request, url) => {
        if (url.pathname === '/admin/emergency/requests') asked.push(url.search);
        return answers({ one: () => response(detail({ status: 'approved' })), write: () => response({ request_id: ID, denied: true }) })(request, url);
    });
    assert.match(text(), /Investigating a live account takeover\./);
    assert.match(text(), /Every other reason type is a written record only/);
    await type(field('Show'), '');
    // Signing in reads the list again, so only the order counts.
    assert.deepEqual([...new Set(asked)], ['?status=pending', '']);
    await press('Open');
    await press('Withdraw approval');
    await reason('asked by mistake');
    await confirm('Deny');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['POST', `/admin/emergency/${ID}/deny`, { reason: 'asked by mistake' }]]);
});

test('a request that already has notes cannot be reviewed over them', async () => {
    const denied = detail({ status: 'denied', reviewed_at: '2026-12-30T01:20:00+00:00', review_notes: 'Not an emergency' });
    await draw('EmergencyAccessPage', answers({ one: () => response(denied) }));
    await press('Open');
    assert.match(text(), /Not an emergency/);
    assert.equal([...state.host.querySelectorAll('button')].some((node) => node.textContent === 'Add review'), false);
});

test('deny sends the reason; a new request sends the scenario, reason and access', async () => {
    await draw('EmergencyAccessPage', answers({ write: (r) => r.path.endsWith('/request')
        ? response({ request_id: ID, status: 'pending', approvals_required: 2, expires_at: '2026-12-30T02:00:00+00:00' })
        : response({ request_id: ID, denied: true }) }));
    await press('Open');
    await press('Deny');
    await reason('no incident open');
    await confirm('Deny');
    await type(field('Why you need it'), 'Investigating a live account takeover.');
    await type(field('Access you need'), 'users:read, calls:read');
    await press('Send request');
    await confirm('Send request');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [
        ['POST', `/admin/emergency/${ID}/deny`, { reason: 'no incident open' }],
        ['POST', '/admin/emergency/request', { scenario: 'security_incident', justification: 'Investigating a live account takeover.', requested_access: ['users:read', 'calls:read'] }],
    ]);
    assert.match(text(), new RegExp(`Keep this reference: ${ID}`));
});

test('the session token is shown once, never stored or logged, and gone after Done; end and review send their text', async () => {
    let current = detail({ status: 'approved' });
    const logged = [], original = { log: console.log, info: console.info, warn: console.warn, error: console.error };
    for (const key of Object.keys(original)) console[key] = (...args) => { logged.push(args.map(String).join(' ')); };
    try {
        await draw('EmergencyAccessPage', answers({ one: () => response(current), write: (r) => {
            if (r.method === 'DELETE') return response({ terminated: true });
            if (r.path.endsWith('/review')) return response({ review_completed: true });
            current = detail({ status: 'used', session_created_at: '2026-12-30T01:10:00+00:00' });
            return response({ session_token: 'SYNTHETIC-SESSION-TOKEN', expires_at: '2026-12-30T05:00:00+00:00', permissions: ['users:read'], warning: 'audited' });
        } }));
        await type('input[name="reference"]', ID);
        await press('Open request');
        await press('Start session');
        await confirm('Start session');
        assert.match(text(), /SYNTHETIC-SESSION-TOKEN/);
        const stored = JSON.stringify([{ ...localStorage }, { ...window.sessionStorage }]);
        assert.equal(stored.includes('SYNTHETIC'), false);
        await press('Done, remove it from the screen');
        assert.equal(html().includes('SYNTHETIC'), false);
        await press('End session');
        await reason('work finished');
        await confirm('End session');
        await press('Add review');
        await reason('nothing unexpected');
        await confirm('Save review');
    } finally { Object.assign(console, original); }
    assert.equal(logged.join(' ').includes('SYNTHETIC'), false);
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [
        ['POST', `/admin/emergency/${ID}/session`, undefined],
        ['DELETE', `/admin/emergency/${ID}/session?reason=work+finished`, undefined],
        ['POST', `/admin/emergency/${ID}/review`, { notes: 'nothing unexpected' }],
    ]);
    assert.equal(state.requests.some((r) => r.path.includes('SYNTHETIC')), false);
});
