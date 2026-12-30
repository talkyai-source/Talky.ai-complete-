// "Data requests" (/admin/dsar) and "Audit log" (/admin/audit).
import assert from 'node:assert/strict';
import test from 'node:test';
import { dom, response, state, text } from './bh-harness.mjs';
import { TENANT, confirm, dialog, draw, field, path, press, refusal, type, writes } from './ops-harness.mjs';

const manifest = { subject_kind: 'phone', counts: { calls: 4, leads: 1 }, complete: true, full_dsar_complete: false, legal_hold: false,
    issues: [], missing_tables: [], coverage: 'x', retained_or_unimplemented_scopes: [{ scope: 'audit_logs', reason: 'Kept by law.' }] };
const entry = { event_id: '90000000-0000-4000-8000-000000000001', event_time: '2026-12-29T10:00:00Z', event_type: 'login_failure',
    event_category: 'AUTHENTICATION', severity: 'MEDIUM', actor_id: null, actor_type: 'system', actor_name: 'System', tenant_id: null,
    resource_type: null, resource_id: null, action: 'login_failed', description: 'Wrong password', ip_address: '203.0.113.5',
    user_agent: null, session_id: null, before_state: null, after_state: null, metadata: { tries: 3 }, compliance_tags: [] };
const audit = (write, integrity = { valid: true, entries_checked: 120, errors: [] }) => (request, url) => {
    if (request.method !== 'GET') return write?.(request);
    if (url.pathname === '/admin/audit/logs') return response([entry]);
    if (url.pathname === `/admin/audit/logs/${entry.event_id}`) return response(entry);
    if (url.pathname === '/admin/audit/stats/failed-logins') return response({ period_days: 7, total_failed: 9, unique_ips: 2, blocked_attempts: 1 });
    if (url.pathname === '/admin/audit/stats/events-by-type') return response({ period_days: 30, events_by_type: { login_failure: 9 } });
    if (url.pathname === '/admin/audit/verify-integrity') return response(integrity);
};
/** jsdom cannot download: record what would be saved. */
const downloads = () => {
    const saved = [], proto = dom.window.HTMLAnchorElement.prototype, click = proto.click;
    const create = URL.createObjectURL, revoke = URL.revokeObjectURL;
    proto.click = function () { saved.push(this.download); };
    URL.createObjectURL = () => 'blob:synthetic'; URL.revokeObjectURL = () => {};
    return { saved, restore: () => { proto.click = click; URL.createObjectURL = create; URL.revokeObjectURL = revoke; } };
};

test('data request: preview sends the one chosen selector; export asks first and saves the file', async () => {
    const files = downloads();
    try {
        await draw('DataRequestsPage', (request) => request.method !== 'POST' ? undefined
            : request.path.endsWith('/preview') ? response(manifest) : new Response('PK', { status: 200 }));
        await type('[aria-label="Workspace"]', TENANT);
        await type('input[name="subject"]', '+442071234567');
        await press('Show what is stored');
        assert.match(text(), /Calls4/); assert.match(text(), /Kept by law\./); assert.match(text(), /holds personal data/);
        await press('Export as a file');
        assert.match(dialog().textContent, /personal data/);
        assert.equal(writes().length, 1, 'only the preview so far');
        await confirm('Export file');
        const scope = { tenant_id: TENANT, phone: '+442071234567' };
        assert.deepEqual(writes().map((r) => [r.method, path(r), r.body]),
            [['POST', '/admin/dsar/preview', scope], ['POST', '/admin/dsar/export', scope]]);
        assert.deepEqual(files.saved, ['data-request.zip']);
        await type('input[name="subject"]', '+442070000000');
        assert.equal(text().includes('Export as a file'), false, 'an old preview cannot be exported for a new question');
    } finally { files.restore(); }
});

test('data request: a refusal shows the server message', async () => {
    await draw('DataRequestsPage', () => refusal('Platform admin access required'));
    await type('[aria-label="Workspace"]', TENANT);
    await type(field('Find by'), 'whole_tenant');
    await press('Show what is stored');
    assert.match(text(), /Platform admin access required/);
    assert.deepEqual(writes()[0].body, { tenant_id: TENANT, whole_tenant: true });
});

test('audit log: entries, counts, filters, details and the intact check', async () => {
    await draw('AuditLogPage', audit());
    assert.match(text(), /Login failed/); assert.match(text(), /Wrong password/); assert.match(text(), /Failed sign-ins, last 7 days9/);
    assert.match(text(), /Login failure9/);
    assert.equal(state.requests.some((r) => path(r) === '/admin/audit/logs?offset=0&limit=50'), true);
    await type(field('Severity'), 'MEDIUM');
    await type(field('Type'), 'login_failure');
    assert.equal(state.requests.some((r) => path(r) === '/admin/audit/logs?severity=MEDIUM&event_type=login_failure&offset=0&limit=50'), true);
    await press('Details');
    assert.match(text(), /203\.0\.113\.5/); assert.match(text(), /"tries": 3/);
    await press('Check the log is intact');
    assert.match(text(), /The log is intact\. 120 entries checked\./);
});

test('audit log: a year with a digit too many never breaks the page', async () => {
    await draw('AuditLogPage', audit());
    await type('input[name="from"]', '20266-12-01');
    await type('input[name="from"]', '999999-12-01');
    assert.match(text(), /Entries/);
    assert.equal(state.host.querySelector('input[name="from"]').getAttribute('max'), '9999-12-31');
});

test('audit log: a broken log says so', async () => {
    await draw('AuditLogPage', audit(undefined, { valid: false, entries_checked: 5, errors: [{ index: 2, event_id: entry.event_id, error: 'hash_mismatch' }] }));
    await press('Check the log is intact');
    assert.match(text(), /NOT intact: 1 problem\(s\) in 5 entries/);
});

test('audit log: export asks first, posts the dates, saves the file and says when it is cut short', async () => {
    const files = downloads();
    try {
        await draw('AuditLogPage', audit(() => new Response('event_id\nExport truncated at 10,000 rows;', { status: 200 })));
        await type('input[name="from"]', '2026-12-01');
        await type('input[name="to"]', '2026-12-30');
        await press('Export');
        assert.equal(writes().length, 0);
        await confirm('Export file');
        const url = new URL(`https://x.invalid${path(writes()[0])}`);
        assert.equal(writes()[0].method, 'POST'); assert.equal(url.pathname, '/admin/audit/logs/export');
        assert.deepEqual(Object.fromEntries(url.searchParams), { start_date: new Date('2026-12-01T00:00:00').toISOString(),
            end_date: new Date('2026-12-30T23:59:59.999').toISOString(), format: 'csv' });
        assert.deepEqual(files.saved, ['audit-log-2026-12-01-to-2026-12-30.csv']);
        assert.match(text(), /The file is not complete/);
    } finally { files.restore(); }
});

test('audit log: a refused export and a refused list show the server message', async () => {
    await draw('AuditLogPage', (request, url) => url.pathname === '/admin/audit/logs' ? refusal('Requires one of: audit:read') : audit(() => refusal('Requires one of: audit:export'))(request, url));
    assert.match(text(), /You do not have permission to see the audit log\. The server said: Requires one of: audit:read/);
    await type('input[name="from"]', '2026-12-01');
    await type('input[name="to"]', '2026-12-30');
    await press('Export');
    await confirm('Export file');
    assert.match(dialog().textContent, /Requires one of: audit:export/);
});
