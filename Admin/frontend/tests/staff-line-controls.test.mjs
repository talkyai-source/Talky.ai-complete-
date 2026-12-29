// Staff add a phone line to a workspace and switch lines on or off (admin/staff_controls.py).
import assert from 'node:assert/strict';
import test from 'node:test';
import { C, act, dom, el, find, render, response, click, button, setInput, settle, state, text, deferred } from './bh-harness.mjs';

const TENANT = '20000000-0000-4000-8000-000000000001';
const LINE = '30000000-0000-4000-8000-000000000001';
const trunk = (extra = {}) => ({
    id: LINE, tenant_id: TENANT, tenant_name: 'Acme Ltd', trunk_name: 'Main line', sip_domain: 'sip.example.com', port: 5060,
    transport: 'udp', direction: 'both', is_active: true, auth_configured: true, role: null, live_registration_status: null,
    live_status_detail: null, live_status_checked_at: null, last_tested_at: null, created_at: null, updated_at: null, ...extra,
});
let write;
const draw = async (row = trunk()) => {
    state.route = (request) => request.method === 'POST' ? write(request)
        : request.path.startsWith('/api/v1/admin/sip-trunks') ? response({ items: [row], total: 1, page: 1, page_size: 20 })
            : response([{ id: TENANT, business_name: 'Acme Ltd' }]);
    await render(el(C.TrunksTable));
    await settle();
};
const change = async (selector, value, proto) => {
    await act(async () => {
        const node = find(selector);
        Object.getOwnPropertyDescriptor(dom.window[proto].prototype, 'value').set.call(node, value);
        node.dispatchEvent(new dom.window.Event(proto === 'HTMLSelectElement' ? 'change' : 'input', { bubbles: true }));
    });
};
const posts = () => state.requests.filter((request) => request.method === 'POST');
const keyOf = (request) => request.headers['Idempotency-Key'];
const openForm = async () => {
    await click('Add a line');
    await settle(320);
    await change('select[aria-label="Workspace"]', TENANT, 'HTMLSelectElement');
    await setInput(find('#line-name'), 'New line');
    await setInput(find('#line-address'), 'sip.provider.com');
};
const signIn = async () => { await setInput(find('#line-username'), 'agent'); await setInput(find('#line-password'), 'S3cret-pass'); };

test('switch off: asks with a reason, says calls can no longer go out, sends a key once', async () => {
    const gate = deferred();
    write = () => gate.promise;
    await draw();
    await click('Switch off');
    assert.match(find('.modal-message').textContent, /"Main line" of the workspace "Acme Ltd"\? Calls that need this line can no longer go out\./);
    assert.equal(button('Switch off line').disabled, true);
    await change('textarea', 'Unpaid account', 'HTMLTextAreaElement');
    await act(async () => { const confirm = button('Switch off line'); confirm.click(); confirm.click(); });
    assert.equal(posts().length, 1);
    assert.equal(posts()[0].path, `/api/v1/admin/sip-trunks/${LINE}/deactivate`);
    assert.deepEqual(posts()[0].body, { reason: 'Unpaid account' });
    assert.match(keyOf(posts()[0]), /^[0-9a-f-]{36}$/);
    await act(async () => gate.resolve(response({ id: LINE, is_active: false })));
    await settle();
    assert.match(find('.success-banner').textContent, /"Main line" is switched off/);
});

test('switch on: an unanswered attempt keeps its key; an answered refusal gets a new one', async () => {
    let answer = () => { throw new Error('socket hang up'); };
    write = () => answer();
    await draw(trunk({ is_active: false }));
    await click('Switch on');
    await change('textarea', 'Paid again', 'HTMLTextAreaElement');
    await click('Switch on line');
    assert.match(find('[role="alert"]').textContent, /socket hang up/);
    answer = () => response({ detail: 'Line limit reached' }, 409);
    await click('Switch on line');
    assert.equal(keyOf(posts()[1]), keyOf(posts()[0]));
    assert.match(find('[role="alert"]').textContent, /Line limit reached/);
    await click('Switch on line');
    assert.notEqual(keyOf(posts()[2]), keyOf(posts()[1]));
    assert.equal(posts()[2].path, `/api/v1/admin/sip-trunks/${LINE}/activate`);
});

test('add a line: creates, then switches on, with its own keys; the password field is private', async () => {
    write = (request) => request.path.endsWith('/sip-trunks') ? response({ id: 'new-line', is_active: false }, 201) : response({ id: 'new-line', is_active: true });
    await draw();
    await openForm();
    const password = find('#line-password');
    assert.equal(password.getAttribute('type'), 'password');
    assert.equal(password.getAttribute('autocomplete'), 'new-password');
    await setInput(find('#line-username'), 'agent');
    assert.equal(button('Add line').disabled, true, 'user name without password');
    await signIn();
    assert.equal(find('input[type="checkbox"]').checked, true);
    await click('Add line');
    await settle();
    assert.equal(posts()[0].path, `/api/v1/admin/tenants/${TENANT}/sip-trunks`);
    assert.deepEqual(posts()[0].body, { trunk_name: 'New line', sip_domain: 'sip.provider.com', port: 5060, transport: 'udp',
        direction: 'both', auth_username: 'agent', auth_password: 'S3cret-pass', metadata: { register: true } });
    assert.equal(posts()[1].path, '/api/v1/admin/sip-trunks/new-line/activate');
    assert.notEqual(keyOf(posts()[0]), keyOf(posts()[1]));
    assert.equal(find('[role="dialog"]') === null, true);
    assert.match(find('.success-banner').textContent, /"New line" was added and switched on/);
    assert.doesNotMatch(text(), /S3cret-pass/);
});

test('add a line: a failed send clears the password, keeps the dialog, and reuses the key on retry', async () => {
    const gate = deferred();
    write = () => gate.promise;
    await draw();
    await openForm();
    await signIn();
    await act(async () => { const add = button('Add line'); add.click(); add.click(); });
    assert.equal(posts().length, 1);
    assert.equal(find('#line-password').value, '');
    await act(async () => gate.resolve(response({ detail: 'Line creation was not confirmed' }, 503)));
    assert.match(find('[role="alert"]').textContent, /Line creation was not confirmed/);
    write = () => response({ error: { code: 'validation_error', message: 'Request payload failed validation',
        details: [{ type: 'value_error', loc: ['body'], msg: 'Value error, sip_domain must be public' }] } }, 422);
    await signIn();
    await click('Add line');
    assert.equal(keyOf(posts()[1]), keyOf(posts()[0]));
    assert.match(find('[role="alert"]').textContent, /sip_domain must be public/);
});

test('add a line: unticked box creates only; a failed switch-on says the line exists', async () => {
    write = () => response({ id: 'new-line', is_active: false }, 201);
    await draw();
    await openForm();
    await act(async () => find('input[type="checkbox"]').click());
    await click('Add line');
    await settle();
    assert.equal(posts().length, 1);
    assert.equal(posts()[0].body.auth_password, undefined);
    assert.match(find('.success-banner').textContent, /It is switched off/);
    write = (request) => request.path.endsWith('/sip-trunks') ? response({ id: 'new-line', is_active: false }, 201) : response({ detail: 'Line limit reached' }, 409);
    await openForm();
    await click('Add line');
    await settle();
    assert.match(find('.error-banner').textContent, /was added, but switching it on was not confirmed\. Line limit reached/);
});

test('Escape closes the add form and focus returns to Add a line', async () => {
    await draw();
    button('Add a line').focus();
    await click('Add a line');
    await act(async () => document.dispatchEvent(new dom.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true })));
    assert.equal(find('[role="dialog"]') === null, true);
    assert.equal(document.activeElement === button('Add a line'), true);
});
