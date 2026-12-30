// Platform admins must complete a second factor before the Admin console admits
// them. The backend does not enforce this yet (BACKEND GAP G2), so a full token
// that arrives without an MFA challenge can only turn the second step on, and only
// a session that carries the local proof-of-MFA marker is restored.
import assert from 'node:assert/strict';
import test from 'node:test';
import { Routes, Route } from 'react-router-dom';
import { C, act, api, el, state, render, response, find, click, setInput } from './bh-harness.mjs';

const ADMIN = { id: 'admin-A', email: 'a@example.invalid', name: 'Admin A', role: 'platform_admin', tenant_id: null };
const AGENT = { id: 'agent-Z', email: 'z@example.invalid', name: 'Agent Z', role: 'agent', tenant_id: 'tenant-Z' };
const fullToken = (me) => ({ access_token: `access-${me.id}`, user_id: me.id, email: me.email, role: me.role, tenant_id: me.tenant_id, mfa_required: false });
const challenge = { access_token: '', mfa_required: true, mfa_challenge_token: 'one-use-challenge-A' };
const denied = () => response({ detail: 'Authentication required' }, 401);
const MARKER = C.MFA_MARKER_KEY;
let currentAuth;
function Probe() {
    currentAuth = C.useAuth();
    return el('p', { 'data-principal': true }, currentAuth.user?.id ?? 'signed out');
}
const principal = () => find('[data-principal]')?.textContent;
const draw = async () => {
    await render(el(C.AuthProvider, null, el(C.MemoryRouter, { initialEntries: ['/login'] },
        el(Probe), el(Routes, null, el(Route, { path: '/login', element: el(C.LoginPage) }), el(Route, { path: '*', element: el('p', null, 'Available section') })))));
};
const signIn = async (email) => {
    await setInput(find('#email'), email); await setInput(find('#password'), 'synthetic-password'); await click('Sign in');
};
const KEY = 'SYNTHETICAUTHENTICATORKEY';
const setupAnswer = () => response({ provisioning_uri: `otpauth://totp/Example:a@example.invalid?secret=${KEY}&issuer=Example`,
    qr_code: 'data:image/png;base64,AAAA', issuer: 'Example', account: ADMIN.email });
const routes = ({ login, me, bearer, setup = setupAnswer, confirm = () => response({}, 500) }) => (request) => {
    if (request.path.endsWith('/auth/login')) return response(login);
    if (request.path.endsWith('/auth/mfa/verify')) return response(fullToken(ADMIN));
    if (request.path.endsWith('/auth/logout')) return response({});
    if (request.path.endsWith('/auth/mfa/setup')) return setup();
    if (request.path.endsWith('/auth/mfa/confirm')) return confirm(request);
    if (request.path.endsWith('/auth/me')) return request.authorization === `Bearer ${bearer}` ? response(me) : denied();
    if (request.path.endsWith('/auth/refresh')) return denied();
    return response({}, 500);
};
const logouts = () => state.requests.filter((request) => request.path.endsWith('/auth/logout'));
const alertText = () => find('.login-error')?.textContent ?? null;
const retryButton = () => [...state.host.querySelectorAll('button')].find((node) => node.textContent.trim() === 'Retry session check');
// These tests exercise the rule itself: the harness must not vouch for 2FA.
test.beforeEach(() => { state.mfaProof = false; api.setToken(null); localStorage.removeItem(MARKER); localStorage.removeItem('admin_token'); });

const sent = (path) => state.requests.filter((request) => request.path.endsWith(path));
const everywhere = () => state.host.innerHTML + JSON.stringify([{ ...localStorage }, { ...window.sessionStorage }]);

test('a password login without a second step opens only its setup, never the console; Cancel ends that session', async () => {
    state.route = routes({ login: fullToken(ADMIN), me: ADMIN, bearer: 'access-admin-A' });
    await draw(); await signIn(ADMIN.email);
    assert.equal(principal(), 'signed out');
    assert.equal(find('h1').textContent, 'Set up two-step sign-in');
    assert.equal(find('img').getAttribute('src'), 'data:image/png;base64,AAAA');
    assert.match(state.host.textContent, new RegExp(KEY));
    assert.equal(localStorage.getItem('admin_token'), null, 'the setup session is never persisted');
    assert.equal(logouts().length, 0);
    await click('Cancel');
    assert.equal(everywhere().includes(KEY), false);
    assert.equal(api.getToken(), null);
    assert.equal(localStorage.getItem('admin_token'), null, 'the refused token is never persisted');
    assert.equal(localStorage.getItem(MARKER), null);
    assert.equal(logouts().length, 1, 'the server session opened by the login is ended');
    assert.equal(logouts()[0].authorization, 'Bearer access-admin-A');
    assert.equal(state.requests.some((request) => request.path.endsWith('/auth/me') && request.authorization === 'Bearer access-admin-A'), false,
        'the refused session is never verified as the signed-in identity');
    assert.ok(find('#password'), 'stays on the password form');
    assert.equal(alertText(), C.MFA_REQUIRED_MESSAGE);
    assert.equal(retryButton(), undefined, 'no session retry is offered for the MFA requirement');
});

test('an old proof in this browser does not let a reload or a second tab in while the setup is open', async () => {
    localStorage.setItem(MARKER, JSON.stringify({ userId: ADMIN.id }));
    state.route = routes({ login: fullToken(ADMIN), me: ADMIN, bearer: 'access-admin-A' });
    await draw(); await signIn(ADMIN.email);
    assert.equal(find('h1').textContent, 'Set up two-step sign-in');
    assert.equal(localStorage.getItem(MARKER), null);
    // The reload: the cookies of the password sign-in still answer /auth/me.
    state.route = (request) => request.path.endsWith('/auth/me') ? response(ADMIN) : request.path.endsWith('/auth/logout') ? response({}) : denied();
    api.setToken(null);
    await render(el('p', null, 'closed'));
    await draw();
    assert.equal(principal(), 'signed out');
    assert.equal(alertText(), C.MFA_REQUIRED_MESSAGE);
});

test('a session that the server knows is without a second step is not opened by a proof in the browser', async () => {
    for (const [known, expected] of [[false, false], [true, true], [null, true]]) {
        localStorage.setItem(MARKER, JSON.stringify({ userId: ADMIN.id }));
        state.route = (request) => request.path.endsWith('/auth/me') ? response({ ...ADMIN, mfa_verified: known }) : response({});
        api.setToken(null);
        await render(el('p', null, 'closed'));
        await draw();
        assert.equal(principal() !== 'signed out', expected, `mfa_verified ${known}`);
    }
});

test('a server that already insists on the second step is explained', async () => {
    state.route = routes({ login: fullToken(ADMIN), me: ADMIN, bearer: 'access-admin-A',
        setup: () => response({ error: { code: 'platform_admin_mfa_required', message: 'Platform administrators must sign in again.' } }, 403) });
    await draw(); await signIn(ADMIN.email);
    assert.match(alertText(), /Another staff member must first open the set-up under Emergency access/);
    assert.equal(principal(), 'signed out');
});

test('the first setup sends the code once, shows the recovery codes once, and ends in a new sign-in with a code', async () => {
    const answer = { enabled: true, recovery_codes: ['AAAA-1111', 'BBBB-2222'], recovery_codes_count: 2, message: 'on' };
    let login = fullToken(ADMIN);
    state.route = (request) => routes({ login, me: ADMIN, bearer: 'access-admin-A',
        confirm: () => request.body.code === '123456' ? response(answer) : response({ detail: 'Invalid TOTP code.' }, 400) })(request);
    await draw(); await signIn(ADMIN.email);
    await setInput(find('#two-step-code'), '12345'); await click('Turn on two-step sign-in');
    assert.equal(sent('/auth/mfa/confirm').length, 0, 'an incomplete code is not sent');
    await setInput(find('#two-step-code'), '000000'); await click('Turn on two-step sign-in');
    assert.match(alertText(), /Invalid TOTP code/);
    assert.equal(find('#two-step-code').value, '');
    await setInput(find('#two-step-code'), '123456'); await click('Turn on two-step sign-in');
    assert.match(state.host.textContent, /AAAA-1111.*BBBB-2222/);
    const next = [...state.host.querySelectorAll('button')].find((node) => node.textContent === 'Continue to sign in');
    assert.equal(next.disabled, true, 'the codes must be saved first');
    assert.equal(principal(), 'signed out');
    await act(async () => find('input[type="checkbox"]').click());
    await click('Continue to sign in');
    assert.equal(logouts().length, 1); assert.equal(logouts()[0].authorization, 'Bearer access-admin-A');
    assert.equal(api.getToken(), null); assert.equal(localStorage.getItem(MARKER), null);
    assert.equal(everywhere().includes('AAAA-1111'), false); assert.equal(everywhere().includes(KEY), false);
    assert.equal(find('[role="status"]').textContent, C.TWO_STEP_ON_MESSAGE);
    login = challenge;
    await signIn(ADMIN.email); await setInput(find('#factor'), '654321'); await click('Verify');
    assert.equal(principal(), ADMIN.id);
});

test('a lost answer never claims that the second step is on; a refused setup shows the server message', async () => {
    state.route = routes({ login: fullToken(ADMIN), me: ADMIN, bearer: 'access-admin-A' });
    await draw(); await signIn(ADMIN.email);
    await setInput(find('#two-step-code'), '123456'); await click('Turn on two-step sign-in');
    assert.equal(sent('/auth/mfa/confirm').length, 1, 'never sent twice');
    assert.match(alertText(), /could not be confirmed.*if you are asked for a code, it is on/);
    assert.equal(logouts().length, 1); assert.equal(principal(), 'signed out');
    state.route = routes({ login: fullToken(ADMIN), me: ADMIN, bearer: 'access-admin-A',
        setup: () => response({ detail: 'Two-factor authentication is not available right now.' }, 503) });
    await signIn(ADMIN.email);
    assert.match(alertText(), /not available right now/);
    assert.equal(find('#two-step-code'), null); assert.equal(logouts().length, 2);
});

test('a role the route guard never admits keeps the existing password-only flow', async () => {
    state.route = routes({ login: fullToken(AGENT), me: AGENT, bearer: 'access-agent-Z' });
    await draw(); await signIn(AGENT.email);
    assert.equal(principal(), AGENT.id);
    assert.equal(logouts().length, 0);
    assert.equal(localStorage.getItem(MARKER), null);
});

test('completing the MFA challenge stores the marker for that user', async () => {
    state.route = routes({ login: challenge, me: ADMIN, bearer: 'access-admin-A' });
    await draw(); await signIn(ADMIN.email);
    assert.equal(principal(), 'signed out'); assert.equal(localStorage.getItem(MARKER), null);
    await setInput(find('#factor'), '123456'); await click('Verify');
    assert.equal(principal(), ADMIN.id);
    assert.deepEqual(JSON.parse(localStorage.getItem(MARKER)), { userId: ADMIN.id });
    assert.equal(logouts().length, 0);
});

for (const [variant, marker] of [['no marker', null], ['another user\'s marker', { userId: 'admin-B' }]]) {
    test(`a restored platform admin session with ${variant} is signed out and sent to /login`, async () => {
        localStorage.setItem('admin_token', 'saved-A');
        if (marker) localStorage.setItem(MARKER, JSON.stringify(marker));
        state.route = routes({ login: challenge, me: ADMIN, bearer: 'saved-A' });
        await draw();
        assert.equal(principal(), 'signed out');
        assert.equal(api.getToken(), null);
        assert.equal(localStorage.getItem('admin_token'), null);
        assert.equal(localStorage.getItem(MARKER), null);
        assert.equal(logouts().length, 1); assert.equal(logouts()[0].authorization, 'Bearer saved-A');
        assert.ok(find('#password'));
        assert.equal(alertText(), C.MFA_REQUIRED_MESSAGE);
    });
}

test('a restored platform admin session with its own marker is admitted', async () => {
    localStorage.setItem('admin_token', 'saved-A');
    localStorage.setItem(MARKER, JSON.stringify({ userId: ADMIN.id }));
    state.route = routes({ login: challenge, me: ADMIN, bearer: 'saved-A' });
    await draw();
    assert.equal(principal(), ADMIN.id);
    assert.equal(logouts().length, 0);
    assert.deepEqual(JSON.parse(localStorage.getItem(MARKER)), { userId: ADMIN.id });
});

test('other sign-in errors keep the session retry control', async () => {
    state.route = (request) => request.path.endsWith('/auth/me') ? response({ detail: 'Gateway down' }, 503) : denied();
    await draw();
    assert.equal(principal(), 'signed out');
    assert.ok(alertText()); assert.notEqual(alertText(), C.MFA_REQUIRED_MESSAGE);
    assert.ok(retryButton());
});
