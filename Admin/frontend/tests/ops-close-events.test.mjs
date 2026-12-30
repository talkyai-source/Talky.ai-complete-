// Close many old security events (POST /admin/security-events/events/close-many).
import assert from 'node:assert/strict';
import test from 'node:test';
import { act, response, settle, state, text, deferred } from './bh-harness.mjs';
import { confirm, dialog, draw, field, path, press, refusal, type, writes } from './ops-harness.mjs';

const event = { event_id: '50000000-0000-4000-8000-000000000001', created_at: '2026-12-29T10:00:00Z', event_type: 'failed_login',
    severity: 'CRITICAL', status: 'open', title: 'Many failed sign-ins', sla_deadline: null };
const answers = (write) => (request, url) => {
    if (request.method !== 'GET') return write(request);
    if (url.pathname === '/admin/security-events/events') return response([event]);
    if (url.pathname === '/admin/abuse/events' || url.pathname === '/admin/abuse/rules') return response([]);
    if (url.pathname === '/admin/security-events/alerts/open') return response({ critical_count: 0, high_count: 0, overdue_count: 0 });
    if (url.pathname === '/admin/security-events/alerts/overdue') return response({ overdue_count: 0 });
};
const before = new Date('2026-12-01T00:00:00').toISOString();
const openEvents = async (write) => { await draw('SafetyPage', answers(write)); await press('Security events'); };
async function fill() {
    await type(field('Type of event to close'), 'failed_login');
    await type(field('Severity to close'), 'HIGH');
    await type(field('Recorded before'), '2026-12-01');
    await type(field('Reason for closing'), ' Old test noise ');
}
const button = (label) => [...state.host.querySelectorAll('button')].find((node) => node.textContent.trim() === label);

test('sends the filter once after confirming; continues only when asked', async () => {
    let gate = deferred();
    await openEvents(() => gate.promise);
    assert.equal(button('Close events').disabled, true);
    await fill();
    await press('Close events');
    assert.match(dialog().textContent, /This cannot be undone\. You can still read single events afterwards\./);
    assert.equal(writes().length, 0);
    await act(async () => { const node = [...dialog().querySelectorAll('button')].find((item) => item.textContent.trim() === 'Close events'); node.click(); node.click(); });
    assert.equal(writes().length, 1);
    assert.deepEqual([writes()[0].method, path(writes()[0])], ['POST', '/admin/security-events/events/close-many']);
    const body = { reason: 'Old test noise', before, event_type: 'failed_login', severity: 'HIGH' };
    assert.deepEqual(writes()[0].body, body);
    await act(async () => gate.resolve(response({ closed: 10000, remaining: 25 })));
    await settle(30);
    assert.match(text(), /Closed: 10000\. Still open with the same choice: 25\./);
    assert.equal(writes().length, 1);
    // A changed form does not change what "Continue closing" sends.
    await type(field('Severity to close'), 'LOW');
    gate = deferred();
    await press('Continue closing');
    assert.equal(writes().length, 1);
    await confirm('Close events');
    assert.deepEqual(writes()[1].body, body);
    await act(async () => gate.resolve(response({ closed: 25, remaining: 0 })));
    await settle(30);
    assert.match(text(), /Closed: 25\. None are left with this choice\./);
    assert.equal(button('Continue closing'), undefined);
});

test('all types and all severities send no filter; a refusal keeps the question open', async () => {
    await openEvents(() => refusal('Platform admin access required'));
    await type(field('Recorded before'), '2026-12-01');
    await type(field('Reason for closing'), 'Old test noise');
    await press('Close events');
    await confirm('Close events');
    assert.deepEqual(writes()[0].body, { reason: 'Old test noise', before });
    assert.match(dialog().textContent, /Platform admin access required/);
    assert.doesNotMatch(text(), /Closed:/);
});
