// "Emergency access": the one thing it opens, resetting a colleague's second sign-in step.
import assert from 'node:assert/strict';
import test from 'node:test';
import { response, state, text } from './bh-harness.mjs';
import { confirm, dialog, draw, field, html, path, press, refusal, type, writes } from './ops-harness.mjs';

const ID = '60000000-0000-4000-8000-000000000002';
const ME = 'ops-admin';
const LOST = '70000000-0000-4000-8000-000000000002';
const staff = [
    { id: ME, email: 'admin@example.invalid', name: 'Admin', role: 'platform_admin', is_active: true },
    { id: LOST, email: 'lost@example.invalid', name: 'Sam Lost', role: 'platform_admin', is_active: true },
    { id: 'gone', email: 'gone@example.invalid', name: 'Gone', role: 'platform_admin', is_active: false },
];
const shown = { opens: 'Reset a colleague’s second sign-in step', subject_name: 'Sam Lost', subject_email: 'lost@example.invalid' };
const detail = (extra = {}) => ({ request_id: ID, requestor_id: ME, scenario: 'platform_admin_lockout',
    justification: 'A colleague lost their phone and codes.', requested_access: ['second_step_reset'], status: 'approved', approvals: [],
    approvers_required: 1, created_at: '2026-12-30T01:00:00+00:00', approved_at: '2026-12-30T01:05:00+00:00', expires_at: '2026-12-30T05:00:00+00:00',
    session_created_at: null, session_terminated_at: null, actions_taken: [], reviewed_at: null, review_notes: null, ...shown, ...extra });
const answers = ({ one = () => detail(), write } = {}) => (request, url) => {
    if (url.pathname === '/admin/users') return response(staff);
    if (request.method !== 'GET') return write?.(request);
    if (url.pathname === '/admin/emergency/requests') return response({ requests: [{ ...detail(), approvals: 1 }] });
    if (url.pathname === `/admin/emergency/${ID}`) return response(one());
};

test('a lockout request names a colleague, not the person asking or an inactive one', async () => {
    await draw('EmergencyAccessPage', answers({ write: () => response({ request_id: ID, status: 'pending', approvals_required: 1, expires_at: '2026-12-30T02:00:00+00:00' }) }));
    assert.match(field('Access you need').closest('label').textContent, /written record only/);
    await type(field('Reason type'), 'platform_admin_lockout');
    assert.equal(field('Access you need'), undefined);
    assert.deepEqual([...field('Locked-out colleague').options].map((option) => option.value), ['', LOST]);
    await type(field('Why you need it'), 'A colleague lost their phone and codes.');
    assert.equal([...state.host.querySelectorAll('button')].find((node) => node.textContent === 'Send request').disabled, true);
    await type(field('Locked-out colleague'), LOST);
    await press('Send request');
    assert.match(dialog().textContent, /Reset the second sign-in step of Sam Lost \(lost@example\.invalid\)/);
    await confirm('Send request');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['POST', '/admin/emergency/request', {
        scenario: 'platform_admin_lockout', justification: 'A colleague lost their phone and codes.',
        requested_access: ['second_step_reset'], subject_user_id: LOST,
    }]]);
});

test('one button starts the session and resets; a failed reset can be tried again and the token is never shown', async () => {
    let current = detail(), tries = 0;
    await draw('EmergencyAccessPage', answers({ one: () => current, write: (r) => {
        if (r.path.endsWith('/session')) {
            current = detail({ status: 'used', session_created_at: '2026-12-30T01:10:00+00:00' });
            return response({ session_token: 'SYNTHETIC-SESSION-TOKEN', expires_at: '2026-12-30T05:00:00+00:00', permissions: [], warning: 'audited' });
        }
        tries += 1;
        if (tries === 1) return refusal('The server is busy.', 503);
        current = detail({ status: 'used', session_created_at: '2026-12-30T01:10:00+00:00', session_terminated_at: '2026-12-30T01:11:00+00:00' });
        return response({ reset: true, next_step: 'They set up a new second step at their next sign-in.' });
    } }));
    assert.match(text(), /For Sam Lost/);
    await press('Open');
    assert.equal([...state.host.querySelectorAll('button')].some((node) => node.textContent === 'Start session'), false);
    await press('Reset their second step');
    assert.match(dialog().textContent, /Sam Lost.*authenticator and recovery codes stop working, they are signed out everywhere, their password stays/);
    assert.equal(writes().length, 0);
    await confirm('Reset second step');
    assert.match(dialog().textContent, /The session started, but the reset did not happen\. The server is busy\./);
    await press('Cancel', dialog());
    assert.match(text(), /not reset yet\. You can try the reset again/);
    assert.equal(html().includes('SYNTHETIC'), false);
    await press('Reset their second step');
    await confirm('Reset second step');
    assert.match(text(), /second sign-in step of Sam Lost \(lost@example\.invalid\) is reset\. They set up a new second step/);
    assert.equal([...state.host.querySelectorAll('button')].some((node) => node.textContent === 'Reset their second step'), false);
    assert.equal(html().includes('SYNTHETIC'), false);
    assert.equal(JSON.stringify([{ ...localStorage }, { ...window.sessionStorage }]).includes('SYNTHETIC'), false);
    const reset = ['POST', `/admin/emergency/${ID}/reset-second-step`, { session_token: 'SYNTHETIC-SESSION-TOKEN' }];
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['POST', `/admin/emergency/${ID}/session`, undefined], reset, reset]);
});

test('somebody else sees whose sign-in is reset but has no reset button', async () => {
    await draw('EmergencyAccessPage', answers({ one: () => detail({ requestor_id: 'someone-else' }) }));
    await press('Open');
    assert.match(text(), /Colleague.*Sam Lost/);
    assert.equal([...state.host.querySelectorAll('button')].some((node) => node.textContent === 'Reset their second step'), false);
});

test('a started session whose token is gone from the page is explained', async () => {
    await draw('EmergencyAccessPage', answers({ one: () => detail({ status: 'used', session_created_at: '2026-12-30T01:10:00+00:00' }) }));
    await press('Open');
    assert.match(text(), /End the session and make a new request/);
    assert.equal([...state.host.querySelectorAll('button')].some((node) => node.textContent === 'Reset their second step'), false);
});
