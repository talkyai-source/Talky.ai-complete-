// "Safety": /admin/abuse (abuse_monitoring.py) and /admin/security-events (security_events.py).
import assert from 'node:assert/strict';
import test from 'node:test';
import { response, state, text } from './bh-harness.mjs';
import { TENANT, confirm, dialog, draw, field, path, press, reason, refusal, type, writes } from './ops-harness.mjs';

const alert = { id: '30000000-0000-4000-8000-000000000001', tenant_id: TENANT, tenant_name: 'Acme Ltd', partner_id: null,
    event_type: 'velocity_spike', severity: 'high', trigger_value: 90, threshold_value: 50, phone_number_called: null, call_id: null,
    destination_country: 'GB', action_taken: 'warn', action_details: null, resolved_at: null, resolved_by: null, resolution_notes: null,
    false_positive: null, created_at: '2026-12-29T10:00:00+00:00' };
const rule = { id: '40000000-0000-4000-8000-000000000001', tenant_id: null, rule_name: 'Too many calls', rule_type: 'velocity_spike',
    parameters: { window: 5 }, warn_threshold: 40, block_threshold: 80, action_on_trigger: 'block', analysis_window_minutes: 60,
    is_active: true, priority: 10, created_at: '2026-12-01T00:00:00+00:00', updated_at: '2026-12-01T00:00:00+00:00' };
const event = { event_id: '50000000-0000-4000-8000-000000000001', created_at: '2026-12-29T10:00:00Z', event_type: 'failed_login',
    severity: 'CRITICAL', status: 'open', tenant_id: TENANT, user_id: null, title: 'Many failed sign-ins', description: 'from one address',
    detection_source: 'manual', evidence: { ip: '203.0.113.9' }, assigned_to: null, resolved_at: null, resolved_by: null,
    resolution_notes: null, auto_action_taken: null, sla_deadline: '2026-12-29T14:00:00Z' };
const answers = (write) => (request, url) => {
    if (request.method !== 'GET') return write?.(request);
    if (url.pathname === '/admin/abuse/events') return response([alert]);
    if (url.pathname === `/admin/abuse/events/${alert.id}`) return response(alert);
    if (url.pathname === '/admin/abuse/rules') return response([rule]);
    if (url.pathname === '/admin/security-events/events') return response([event]);
    if (url.pathname === `/admin/security-events/events/${event.event_id}`) return response(event);
    if (url.pathname === '/admin/security-events/alerts/open') return response({ critical_count: 3, high_count: 2, overdue_count: 1, alerts: [] });
    if (url.pathname === '/admin/security-events/alerts/overdue') return response({ overdue_count: 7, alerts: [] });
};
const fields = { rule_name: 'Too many calls', rule_type: 'velocity_spike', parameters: { window: 5 }, warn_threshold: 40,
    block_threshold: 80, action_on_trigger: 'block', analysis_window_minutes: 60, priority: 10, is_active: true };

test('abuse alerts list and details; marking a false alarm sends the note after confirming', async () => {
    await draw('SafetyPage', answers(() => response({ ...alert, resolved_at: '2026-12-30T00:00:00+00:00' })));
    assert.match(text(), /Acme Ltd/); assert.match(text(), /Velocity spike/); assert.match(text(), /Many calls in a short time/); assert.match(text(), /Too many calls/);
    await press('Details');
    assert.match(text(), /Measured90/);
    await press('False alarm');
    assert.equal(writes().length, 0);
    await reason('our own load test');
    await confirm('Mark as false alarm');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]),
        [['POST', `/admin/abuse/events/${alert.id}/resolve`, { notes: 'our own load test', false_positive: true }]]);
    assert.equal(dialog(), null);
});

test('turning a rule off sends the whole rule; delete asks first; a refusal shows the message', async () => {
    await draw('SafetyPage', answers(() => refusal('Platform admin access required')));
    assert.match(text(), /Rules are checked before each outbound call\./);
    await press('Turn off');
    assert.match(dialog().textContent, /will be saved as off for every workspace\./);
    await confirm('Turn off');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['PUT', `/admin/abuse/rules/${rule.id}`, { ...fields, is_active: false }]]);
    assert.match(dialog().textContent, /Platform admin access required/);
    await press('Cancel', dialog());
    await press('Delete');
    assert.match(dialog().textContent, /deleted for every workspace/);
    assert.equal(writes().length, 1);
    await confirm('Delete rule');
    assert.deepEqual([writes()[1].method, path(writes()[1])], ['DELETE', `/admin/abuse/rules/${rule.id}`]);
});

test('a new rule is posted with the typed values; bad extra settings are not sent', async () => {
    await draw('SafetyPage', answers(() => response(rule, 201)));
    await press('New rule');
    await type(field('Rule name'), 'Night calls');
    await type(field('Checks for'), 'toll_fraud');
    await type(field('When found'), 'block');
    await type(field('Stop at'), '5');
    await type(field('Extra settings'), 'not json');
    await press('Save rule');
    assert.match(text(), /Extra settings must look like/); assert.equal(dialog(), null);
    await type(field('Extra settings'), '{"from": 22}');
    await press('Save rule');
    await confirm('Save rule');
    assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]), [['POST', '/admin/abuse/rules', {
        rule_name: 'Night calls', rule_type: 'toll_fraud', action_on_trigger: 'block', parameters: { from: 22 }, warn_threshold: null,
        block_threshold: 5, analysis_window_minutes: 60, priority: 100, is_active: true,
    }]]);
});

test('security events: counts, details, resolve and escalate send their text as query values', async () => {
    await draw('SafetyPage', answers(() => response(event)));
    await press('Security events');
    assert.match(text(), /Open critical3/); assert.match(text(), /Past their deadline \(all severities\)7/);
    assert.match(text(), /Many failed sign-ins/);
    await type(field('Status'), 'open');
    await press('Details');
    assert.equal(state.requests.some((r) => path(r) === '/admin/security-events/events?status=open&offset=0&limit=50'), true);
    await press('Resolve');
    await reason('blocked the address');
    await confirm('Resolve');
    await press('Escalate');
    await reason('needs a senior');
    await confirm('Escalate');
    assert.deepEqual(writes().map((r) => [r.method, path(r)]), [
        ['POST', `/admin/security-events/events/${event.event_id}/resolve?resolution_notes=blocked+the+address`],
        ['POST', `/admin/security-events/events/${event.event_id}/escalate?reason=needs+a+senior`],
    ]);
});

test('a refused alert list says there is no permission', async () => {
    await draw('SafetyPage', (request, url) => url.pathname.startsWith('/admin/abuse') ? refusal('Platform admin access required') : undefined);
    assert.match(text(), /You do not have permission to see the alerts\. The server said: Platform admin access required/);
});
