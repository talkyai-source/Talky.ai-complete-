// The staff pages added with ops-api.ts, on the shared DOM harness (bh-harness.mjs):
// real React and effects in jsdom, stubbed fetch, no network.
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';
import { act, dom, el, render, response, settle, state } from './bh-harness.mjs';

const bundle = await build({
    stdin: {
        contents: `
            export { DoNotCallPage } from './src/pages/DoNotCallPage';
            export { SafetyPage } from './src/pages/SafetyPage';
            export { EmergencyAccessPage } from './src/pages/EmergencyAccessPage';
            export { StoredKeysPage } from './src/pages/StoredKeysPage';
            export { DataRequestsPage } from './src/pages/DataRequestsPage';
            export { AuditLogPage } from './src/pages/AuditLogPage';
            export { PlansPage } from './src/pages/PlansPage';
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
export const P = loaded.exports;

export const TENANT = '20000000-0000-4000-8000-000000000001';
const ADMIN = { id: 'ops-admin', email: 'admin@example.invalid', name: 'Admin', role: 'platform_admin', tenant_id: null };
/** The server's error envelope (core/error_handlers.py). */
export const refusal = (message, status = 403) => response({ error: { code: 'forbidden', message } }, status);

/** `answers(request, url)` handles the page's own calls; sign-in and the workspace filter are answered here. */
export async function draw(page, answers) {
    state.route = (request) => {
        const url = new URL(`https://x.invalid${request.path}`);
        url.pathname = url.pathname.replace('/api/v1', '');
        if (url.pathname === '/auth/me') return response(ADMIN);
        if (url.pathname === '/admin/tenants') return response([{ id: TENANT, business_name: 'Acme Ltd' }]);
        return answers(request, url) ?? response({ detail: 'unrouted synthetic request' }, 500);
    };
    await render(el(P.AuthProvider, null, el(P.MemoryRouter, null, el(P[page]))));
    await settle(30);
}
export const writes = () => state.requests.filter((request) => request.method !== 'GET' && !request.path.includes('/auth/'));
export const path = (request) => request.path.replace('/api/v1', '');
export const dialog = () => state.host.querySelector('[role="dialog"]');
export const html = () => state.host.innerHTML + [...state.host.querySelectorAll('input, textarea')].map((node) => node.value).join(' ');

const PROTOTYPES = { INPUT: 'HTMLInputElement', TEXTAREA: 'HTMLTextAreaElement', SELECT: 'HTMLSelectElement' };
export async function type(selector, value) {
    const node = typeof selector === 'string' ? state.host.querySelector(selector) : selector;
    assert.ok(node, `Missing field ${selector}; DOM: ${state.host.textContent}`);
    await act(async () => {
        Object.getOwnPropertyDescriptor(dom.window[PROTOTYPES[node.tagName]].prototype, 'value').set.call(node, value);
        node.dispatchEvent(new dom.window.Event(node.tagName === 'SELECT' ? 'change' : 'input', { bubbles: true }));
    });
    await settle();
}
/** The field whose visible label starts with this text. */
export const field = (label) => [...state.host.querySelectorAll('label')].find((node) => node.textContent.startsWith(label))?.querySelector('input, select, textarea');
export async function press(label, scope = state.host) {
    const node = [...scope.querySelectorAll('button')].find((item) => item.textContent.trim() === label || item.getAttribute('aria-label') === label);
    assert.ok(node, `Missing button ${label}; DOM: ${state.host.textContent}`);
    assert.equal(node.disabled, false, `${label} is disabled`);
    await act(async () => node.click());
    await settle(30);
}
export const confirm = (label) => press(label, dialog());
export const reason = (value) => type(dialog().querySelector('textarea'), value);
