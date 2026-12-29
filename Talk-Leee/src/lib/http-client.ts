import { getBrowserAuthToken, setBrowserAuthToken } from "@/lib/auth-token";
import { SessionCoordinationError, withBrowserSessionLock } from "@/lib/browser-session";
import { noteSignInEnded } from "@/lib/sign-in-ended";

export type HttpMethod = "GET" | "POST" | "PUT" | "PATCH" | "DELETE";

export type UnifiedApiError = {
    status?: number;
    code: string;
    message: string;
    details?: unknown;
    retryAfterMs?: number;
    requestId?: string;
};

export class ApiClientError extends Error {
    readonly status?: number;
    readonly code: string;
    readonly details?: unknown;
    readonly retryAfterMs?: number;
    readonly requestId?: string;
    readonly url: string;
    readonly method: HttpMethod;
    // Set only by local acquisition failures, never by an HTTP error envelope.
    readonly sessionRequestNotSent?: true;

    constructor(init: UnifiedApiError & { url: string; method: HttpMethod; sessionRequestNotSent?: true }) {
        super(init.message);
        this.name = "ApiClientError";
        this.status = init.status;
        this.code = init.code;
        this.details = init.details;
        this.retryAfterMs = init.retryAfterMs;
        this.requestId = init.requestId;
        this.url = init.url;
        this.method = init.method;
        this.sessionRequestNotSent = init.sessionRequestNotSent;
    }
}

export function isApiClientError(err: unknown): err is ApiClientError {
    return err instanceof Error && err.name === "ApiClientError";
}

type QueryValue = string | number | boolean | null | undefined;

export type HttpRequestOptions<TBody = unknown> = {
    path: string;
    method?: HttpMethod;
    query?: Record<string, QueryValue>;
    params?: Record<string, QueryValue>; // Alias for query
    headers?: Record<string, string | undefined>;
    body?: TBody;
    timeoutMs?: number;
    signal?: AbortSignal;
    ownsOperation?: () => boolean;
    // When true, a 401 on this request does NOT clear the stored token or fire
    // the global session-expired redirect — it just throws so the caller can
    // handle it locally. Use for AUTH PROBES (/auth/me bootstrap) and OPTIONAL
    // background calls (e.g. the assistant model picker): an anonymous visitor's
    // probe 401 must not bounce them to /login, and an optional widget's 401
    // must not tear down a live session. Real authed calls omit this so genuine
    // expiry still redirects.
    suppressAuthRedirect?: boolean;
    // Verify an explicitly supplied credential without substituting the
    // browser's current refresh-cookie identity if that credential is rejected.
    skipAuthRefresh?: boolean;
};

type TokenStorage = {
    get: () => string | null;
    set: (token: string | null) => void;
};

export type HttpClientConfig = {
    baseUrl: string;
    getToken?: () => string | null;
    setToken?: (token: string | null) => void;
    requestInterceptors?: Array<(init: { url: string; init: RequestInit }) => Promise<{ url: string; init: RequestInit }> | { url: string; init: RequestInit }>;
    responseInterceptors?: Array<(res: Response) => Promise<Response> | Response>;
};

function normalizeBaseUrl(baseUrl: string) {
    return baseUrl.endsWith("/") ? baseUrl.slice(0, -1) : baseUrl;
}

function buildUrl(baseUrl: string, path: string, query?: Record<string, QueryValue>) {
    const cleanPath = path.startsWith("/") ? path : `/${path}`;
    const url = new URL(`${normalizeBaseUrl(baseUrl)}${cleanPath}`);
    if (query) {
        for (const [k, v] of Object.entries(query)) {
            if (v === undefined || v === null) continue;
            url.searchParams.set(k, String(v));
        }
    }
    return url.toString();
}

function readRetryAfterMs(res: Response) {
    const raw = res.headers.get("retry-after");
    if (!raw) return undefined;
    const seconds = Number(raw);
    if (Number.isFinite(seconds)) return Math.max(0, seconds) * 1000;
    const dateMs = Date.parse(raw);
    if (Number.isFinite(dateMs)) return Math.max(0, dateMs - Date.now());
    return undefined;
}

async function readBody(res: Response) {
    const ct = res.headers.get("content-type") ?? "";
    // Also RFC 9457 `application/problem+json`: read as text, every refusal from
    // those endpoints surfaced as "Request failed" instead of its own detail.
    if (/\bapplication\/(?:[\w.-]+\+)?json\b/i.test(ct)) {
        try {
            return await res.json();
        } catch {
            return undefined;
        }
    }
    try {
        const text = await res.text();
        return text.length ? text : undefined;
    } catch {
        return undefined;
    }
}

// A 422 from this API lists the refused fields in `details` (our envelope) or
// as a raw `detail` list (FastAPI). Say which field and why, up to three.
function fieldErrorMessage(status: number | undefined, details: unknown): string | undefined {
    if (status !== 422 || !Array.isArray(details)) return undefined;
    const parts: string[] = [];
    for (const item of details) {
        if (!item || typeof item !== "object") continue;
        const { loc, msg } = item as { loc?: unknown; msg?: unknown };
        if (typeof msg !== "string" || !msg.trim()) continue;
        const text = msg.replace(/^Value error,\s*/i, "").trim();
        const name = Array.isArray(loc) ? [...loc].reverse().find((seg) => typeof seg === "string" && seg !== "body") : undefined;
        const label = typeof name === "string" ? name.replace(/_/g, " ").replace(/^./, (c) => c.toUpperCase()) : undefined;
        const part = label ? `${label}: ${text}` : text;
        if (!parts.includes(part)) parts.push(part);
        if (parts.length === 3) break;
    }
    return parts.length ? parts.join("; ") : undefined;
}

function defaultMessageForStatus(status?: number) {
    if (status === 401) return "Unauthorized";
    if (status === 403) return "Forbidden";
    if (status === 429) return "Rate limited";
    if (status && status >= 500) return "Server error";
    return "Request failed";
}

// ──────────────────────────────────────────────────────────────────────────
// Session-expired handler (single source of truth for 401 redirects)
//
// Before this, every page that called the API directly via fetch / a service
// had its own try/catch with a per-page 401 check. Some pages redirected,
// others showed a red error message and stayed put — inconsistent, and a
// "still functional but expired" call was the result. The fix is to handle
// the redirect ONCE, at the http-client layer, so every consumer (react-
// query, direct fetch wrappers, manual try/catch) gets the same behaviour.
//
// The handler is module-level + idempotent. Multiple parallel requests
// hitting 401 simultaneously trigger exactly one redirect.
// ──────────────────────────────────────────────────────────────────────────

let _sessionExpiredHandler: (() => void) | null = null;
let _sessionExpiredFired = false;
let _freshLoginUntil = 0;

// ──────────────────────────────────────────────────────────────────────────
// Token provider — Phase 2 of the universal-auth-state refactor.
//
// Before this, every HttpClient instance defaulted to reading the Bearer
// token from `localStorage["talklee.auth.token"]` AT REQUEST TIME. That
// works but it means components and other readers also have to reach into
// localStorage themselves to "see" the current token — there's no
// reactive subscription, and a token rotation isn't visible to a
// component that did `useMemo(() => getBrowserAuthToken(), [])` at mount.
//
// With Phase 2's universal model, `AuthContext` becomes the single owner
// of the token state. It installs itself as the provider on mount via
// `setTokenProvider(() => authContextState.accessToken)`. The HTTP client
// then reads `_externalTokenProvider()` (when set) at request time, so
// any rotation in AuthContext is automatically picked up by every API
// call without anyone re-reading localStorage.
//
// We deliberately do NOT import AuthContext here to avoid a circular
// import (auth-context.tsx imports `api` which depends on this module).
// The deferred-injection pattern: AuthContext mounts → calls
// setTokenProvider in a useEffect → from that point on, every request
// reads the live token. The brief pre-mount window (between this module
// loading and AuthProvider mounting) falls back to the localStorage
// reader — which is what every request did before Phase 2 anyway, so
// the SSR + first-paint paths are unchanged.
// ──────────────────────────────────────────────────────────────────────────
let _externalTokenProvider: (() => string | null) | null = null;
let _externalTokenWriter: ((token: string | null) => void) | null = null;
export type RequestIdentity = { userId: string; tenantId?: string };
let _requestIdentity: RequestIdentity | null = null;
let _identityEpoch = 0;
// Read-only ownership boundary for consequential dialogs. It contains no token.
export function getRequestIdentityGeneration() { return _identityEpoch; }
const identityListeners = new Set<() => void>();
export function subscribeRequestIdentityGeneration(listener: () => void) {
    identityListeners.add(listener);
    return () => { identityListeners.delete(listener); };
}
function advanceIdentityGeneration() {
    _identityEpoch += 1;
    for (const listener of [...identityListeners]) listener();
}
const COOKIE_SESSION_PATHS = new Set([
    "/auth/login", "/auth/mfa/verify", "/auth/logout", "/auth/logout-all",
    "/auth/refresh", "/auth/passkeys/login/complete", "/auth/signup/complete",
]);
function changesSessionCookies(path: string, method: HttpMethod) {
    return method === "POST" && COOKIE_SESSION_PATHS.has(path.split(/[?#]/)[0].replace(/\/+$/, ""));
}
async function sessionRequest<T>(baseUrl: string, url: string, run: () => Promise<T>, signal?: AbortSignal) {
    try { return await withBrowserSessionLock(baseUrl, run, signal); }
    catch (error) {
        if (error instanceof SessionCoordinationError) throw new ApiClientError({
            code: error.code, message: error.message, url, method: "POST", sessionRequestNotSent: true,
        });
        throw error;
    }
}
const PUBLIC_AUTH_PATHS = new Set([
    "/auth/login", "/auth/verify-otp", "/auth/signup/start", "/auth/signup/verify-code",
    "/auth/signup/complete", "/auth/register", "/auth/forgot-password", "/auth/reset-password",
    "/auth/passkey-check", "/auth/passkeys/login/begin", "/auth/passkeys/login/complete", "/auth/mfa/verify",
    // QA F1-15 / D4-2: an invited person is signed out when they join.
    "/auth/invites/preview", "/auth/invites/accept",
    // The "verify your email" link opens a page that has no session yet.
    "/auth/verify-email", "/auth/verify-email/resend",
]);
function managesSession(path: string) {
    return PUBLIC_AUTH_PATHS.has(path) || COOKIE_SESSION_PATHS.has(path);
}
// QA F1-27: a failed connection used to surface the browser's own text
// ("Failed to fetch", "Load failed"), e.g. "Save failed — Failed to fetch".
function networkErrorMessage() {
    return typeof navigator !== "undefined" && navigator.onLine === false
        ? "You appear to be offline. Reconnect, then try again."
        : "Could not reach the server. Check your connection, then try again.";
}

// Requests that sign in or out, or establish the identity itself, are never fenced.
function identityExempt(path: string, method: HttpMethod) {
    return managesSession(path) || (method === "GET" && (path === "/auth/me" || path === "/me" || path === "/health"
        // Public terms, the same for everybody. A visitor reads them before any sign-in.
        || path === "/auth/appsumo/offer"));
}

// QA F1-19: a page segment can start its first reads after AuthProvider armed
// the identity fence but before /auth/me answered. Those reads wait for that
// check and are then sent as the verified identity. Only a verification lets
// them go; an account change, a sign-out or an anonymous result releases them
// unsent. The bound outlasts /auth/me's own 12 s timeout. Writes never wait.
const IDENTITY_WAIT_MS = 15_000;
const identityWaiters = new Set<(verified: boolean) => void>();
function releaseIdentityWaiters(verified: boolean) {
    for (const release of [...identityWaiters]) release(verified);
}
function waitForRequestIdentity(signal?: AbortSignal) {
    return new Promise<boolean>((resolve) => {
        if (signal?.aborted) return resolve(false);
        const release = (verified: boolean) => {
            identityWaiters.delete(release);
            clearTimeout(timer);
            signal?.removeEventListener("abort", onAbort);
            resolve(verified);
        };
        const onAbort = () => release(false);
        const timer = setTimeout(() => release(false), IDENTITY_WAIT_MS);
        identityWaiters.add(release);
        signal?.addEventListener("abort", onAbort);
    });
}

export function setRequestIdentity(identity: RequestIdentity | null) {
    // Only replacing or clearing a verified identity is an account change. The
    // first verification after a page load is not: requests a page sent before
    // /auth/me answered used that same session, and failing them showed "Your
    // sign-in changed" on every refresh. Logout and cross-tab changes still
    // invalidate pending work through invalidateRequestIdentity().
    if (_requestIdentity !== null && JSON.stringify(identity) !== JSON.stringify(_requestIdentity)) advanceIdentityGeneration();
    _requestIdentity = identity ? { ...identity } : null;
    releaseIdentityWaiters(identity !== null);
}

export function invalidateRequestIdentity() {
    advanceIdentityGeneration();
    _requestIdentity = null;
    releaseIdentityWaiters(false);
}

// The first sign-in check after a page load. A request made while it is
// pending waits for the answer instead of failing with identity_unverified:
// it belongs to the same session the check is reading. Account switches and
// logout never open this window, so they still refuse pending work.
let _signInCheck: Promise<void> | null = null;
export function beginRequestIdentityCheck(): () => void {
    let settle!: () => void;
    const pending = new Promise<void>(resolve => { settle = resolve; });
    _signInCheck = pending;
    return () => {
        if (_signInCheck === pending) _signInCheck = null;
        settle();
    };
}

export function setTokenProvider(fn: (() => string | null) | null, writer?: (token: string | null) => void) {
    _externalTokenProvider = fn;
    _externalTokenWriter = fn ? writer ?? null : null;
    if (!fn) invalidateRequestIdentity();
}


// Grace window after a fresh login. Any 401 (including one from
// /auth/refresh failing) inside this window is treated as a transient
// race — we do NOT fire session-expired and do NOT clear the stored
// token. The user just got a valid login response; bouncing them back
// to /login because /auth/me 401'd a few hundred ms later is the bug
// users keep hitting on prod.
//
// Causes the grace window covers:
//   - Clock skew between client JWT iat and server's "not before"
//   - Browser cookie commit lagging the localStorage write
//   - Refresh token rotation racing with parallel /auth/me calls
//   - Stale cookies from a prior origin (vercel.app) still in the jar
// 15s window — same value Auth0 / Clerk use for the post-login race
// against cookie commit + JWT iat skew. 8s wasn't enough on slow networks.
const FRESH_LOGIN_GRACE_MS = 15000;

export function markFreshLogin() {
    _refusedRenewalFor = null;
    _sessionExpiredFired = false;
    _freshLoginUntil = Date.now() + FRESH_LOGIN_GRACE_MS;
}

/**
 * AH-Phase-E: clear the grace window immediately. Called by
 * AuthContext.logout so a user who logs in and out within 15s doesn't
 * leave a lingering suppression window — a subsequent 401 in the next
 * remnant seconds would otherwise be silently swallowed instead of
 * bouncing the now-anonymous user.
 */
export function clearFreshLoginGrace() {
    _refusedRenewalFor = null;
    _freshLoginUntil = 0;
}

// Exported so the auth-context catches + dashboard-layout guard can
// consult it. Without this, a transient 401 from `api.getMe()` thrown
// to a downstream `.catch(() => setUser(null))` re-triggers the bounce
// even though we suppressed `fireSessionExpired()` here.
export function isWithinFreshLoginGrace(): boolean {
    return Date.now() < _freshLoginUntil;
}

export function setSessionExpiredHandler(fn: (() => void) | null) {
    _sessionExpiredHandler = fn;
    // Reset the fired latch so a logout → login round-trip can re-arm.
    _sessionExpiredFired = false;
}

/**
 * Reset the "already fired" latch. Call after a successful login so the
 * next 401 fires the redirect again.
 */
export function resetSessionExpiredLatch() {
    _refusedRenewalFor = null;
    _sessionExpiredFired = false;
}

function fireSessionExpired() {
    // Don't bounce the user back to /login if they JUST finished a
    // successful login round-trip. Within FRESH_LOGIN_GRACE_MS the
    // backend session is still settling (cookie commits, JWT iat skew,
    // refresh-token rotation race) — any 401 here is almost certainly
    // transient and we should let the request fail soft instead of
    // tearing down auth state.
    if (isWithinFreshLoginGrace()) {
        if (typeof console !== "undefined" && process.env.NODE_ENV !== "production") {
            console.debug("[auth] session-expired swallowed inside fresh-login grace window");
        }
        return;
    }
    noteSignInEnded();
    if (_sessionExpiredFired) return;
    _sessionExpiredFired = true;
    if (!_sessionExpiredHandler) return;
    try {
        _sessionExpiredHandler();
    } catch {
        // Handler errors must never break the request pipeline.
    }
}

function defaultTokenStorage(): TokenStorage {
    let mem: string | null = null;
    return {
        get: () => {
            // AuthContext owns the current identity, including an explicit
            // absence. Never revive a stale stored token after local logout.
            if (_externalTokenProvider) {
                try {
                    return _externalTokenProvider();
                } catch {
                    return null;
                }
            }
            if (typeof window === "undefined") return mem;
            return getBrowserAuthToken();
        },
        set: (token) => {
            if (_externalTokenWriter) {
                _externalTokenWriter(token);
                return;
            }
            mem = token;
            setBrowserAuthToken(token);
        },
    };
}

// Shared, single-flight refresh-on-401. The cookie-auth backend
// (Phase A) rotates the short-lived `talky_at` access cookie via
// `POST /api/v1/auth/refresh` using the `talky_rt` refresh cookie. The
// HTTP client retries any first-time 401 once, after a successful
// refresh. Concurrent 401s share a single in-flight refresh promise so
// a thundering herd doesn't trigger N rotations.
type RefreshResult = { ok: boolean; status?: number; accessToken?: string; userId?: string; tenantId?: string };
const _refreshInFlight = new Map<string, Promise<RefreshResult>>();
// The identity whose renewal the server REFUSED (401/403). Until a new sign-in,
// another identity or a sibling tab's renewed token, asking again with the same
// dead cookie only fills the server log. Module state only: a page load starts clean.
let _refusedRenewalFor: string | null = null;
const REFRESH_TIMEOUT_MS = 10_000;
let _refreshTimeoutMs = REFRESH_TIMEOUT_MS;

// Access tokens this client rotated, as "epoch + from" -> to. A request that
// started before a rotation by a sibling request (same identity epoch, same
// verified user/tenant) is still the same sign-in, not an account switch.
const _rotations = new Map<string, string>();
const MAX_TRACKED_ROTATIONS = 64;
const MAX_ROTATION_HOPS = 16;
const rotationKey = (epoch: number, token: string) => JSON.stringify([epoch, token]);
function recordRotation(epoch: number, from: string | null, to: string) {
    if (!from || from === to) return;
    _rotations.set(rotationKey(epoch, from), to);
    if (_rotations.size > MAX_TRACKED_ROTATIONS) _rotations.delete(_rotations.keys().next().value!);
}
/** The newest token this client rotated `from` into, or `from` itself. */
function rotatedSuccessor(epoch: number, from: string | null): string | null {
    let cur = from;
    for (let hop = 0; cur && hop < MAX_ROTATION_HOPS; hop++) {
        const next = _rotations.get(rotationKey(epoch, cur));
        if (!next) break;
        cur = next;
    }
    return cur;
}

/**
 * A sibling tab renewed this sign-in's token (same user, tenant and session).
 * Record it the way this client records its own renewal, so requests already in
 * flight with `from` stay valid instead of failing as an account change.
 */
export function adoptSiblingTabRotation(from: string, to: string) {
    _refusedRenewalFor = null;
    recordRotation(_identityEpoch, from, to);
}

/** Test-only: shorten (or, with null, restore) the refresh timeout. */
export function __setRefreshTimeoutMsForTests(ms: number | null) {
    _refreshTimeoutMs = ms ?? REFRESH_TIMEOUT_MS;
}

async function tryRefresh(baseUrl: string, refreshUrl: string, key: string, headers: Record<string, string>, assertOwner: () => void): Promise<RefreshResult> {
    const existing = _refreshInFlight.get(key);
    if (existing) return existing;
    const promise = sessionRequest(baseUrl, refreshUrl, async () => {
        assertOwner();
        const controller = new AbortController();
        const timeoutId = setTimeout(() => controller.abort(), _refreshTimeoutMs);
        try {
            // Every request waiting on this shared promise inherits its fate, and the
            // per-request timeoutMs does not cover it: bound the refresh itself.
            const res = await fetch(refreshUrl, {
                method: "POST",
                credentials: "include",
                headers,
                signal: controller.signal,
            });
            const body = res.ok && res.headers.get("content-type")?.includes("application/json")
                ? await res.json() as Record<string, unknown> : undefined;
            return { ok: res.ok, status: res.status,
                accessToken: typeof body?.access_token === "string" ? body.access_token : undefined,
                userId: typeof body?.user_id === "string" ? body.user_id : undefined,
                tenantId: typeof body?.tenant_id === "string" ? body.tenant_id : undefined };
        } catch {
            return { ok: false };
        } finally {
            clearTimeout(timeoutId);
        }
    }).finally(() => { setTimeout(() => { if (_refreshInFlight.get(key) === promise) _refreshInFlight.delete(key); }, 0); });
    _refreshInFlight.set(key, promise);
    return promise;
}

/** Test-only: reset module-level refresh state between tests. */
export function __resetRefreshStateForTests() {
    _refreshInFlight.clear();
    _rotations.clear();
    _refusedRenewalFor = null;
}

export function createHttpClient(config: HttpClientConfig) {
    const baseUrl = normalizeBaseUrl(config.baseUrl);
    const storage = defaultTokenStorage();
    const getToken = config.getToken ?? storage.get;
    const setToken = config.setToken ?? storage.set;

    const requestInterceptors = config.requestInterceptors ?? [];
    const responseInterceptors = config.responseInterceptors ?? [];

    // Refresh endpoint lives at the same baseUrl; the backend mounts it
    // at /auth/refresh (after the /api/v1 prefix that baseUrl already
    // includes for FastAPI clients, or under /api/v1/auth/refresh when
    // routed through the Next.js proxy).
    const refreshUrl = `${baseUrl}/auth/refresh`;

    function captureScope() {
        return { token: getToken(), epoch: _identityEpoch, identity: _requestIdentity ? { ..._requestIdentity } : null };
    }
    type RequestScope = ReturnType<typeof captureScope>;
    // A read that would meet the identity fence in raw() waits for the sign-in
    // check instead (QA F1-19), and its scope is captured only after that.
    function awaitsIdentity(opts: HttpRequestOptions) {
        return (opts.method ?? "GET") === "GET" && !!_externalTokenProvider && !_requestIdentity && !identityExempt(opts.path, "GET");
    }
    async function verifiedScope(opts: HttpRequestOptions) {
        if (!await waitForRequestIdentity(opts.signal)) {
            const url = buildUrl(baseUrl, opts.path, opts.query ?? opts.params);
            if (opts.signal?.aborted) throw new ApiClientError({ code: "aborted", message: "Request aborted", url, method: "GET" });
            throw new ApiClientError({ code: "identity_unverified", message: "Please wait while your sign-in is checked, then try again.", url, method: "GET" });
        }
        return captureScope();
    }
    // The current token is the scope's own, or one this client rotated it into.
    function tokenStillOurs(scope: RequestScope) {
        const current = getToken();
        return current === scope.token || (current !== null && current === rotatedSuccessor(scope.epoch, scope.token));
    }
    function assertScope(scope: RequestScope, opts: HttpRequestOptions) {
        if (_identityEpoch !== scope.epoch || !tokenStillOurs(scope)) {
            throw new ApiClientError({ code: "identity_changed",
                message: "Your sign-in changed while this request was pending. Check saved results before submitting it again.",
                url: buildUrl(baseUrl, opts.path, opts.query ?? opts.params), method: opts.method ?? "GET" });
        }
        if (opts.signal?.aborted || (opts.ownsOperation && !opts.ownsOperation())) {
            throw new ApiClientError({ code: "operation_cancelled", message: "This request no longer belongs to the active sign-in attempt.",
                url: buildUrl(baseUrl, opts.path, opts.query ?? opts.params), method: opts.method ?? "GET" });
        }
    }
    function identityHeaders(scope: RequestScope) {
        const headers: Record<string, string> = {};
        if (scope.identity) {
            headers["X-Talky-Expected-User"] = scope.identity.userId;
            headers["X-Talky-Expected-Tenant"] = scope.identity.tenantId ?? "";
        }
        return headers;
    }
    async function refreshForScope(scope: RequestScope, opts: HttpRequestOptions) {
        assertScope(scope, opts);
        // A sibling request already rotated the token this one was sent with:
        // adopt it and retry rather than spending the refresh cookie again.
        const rotated = rotatedSuccessor(scope.epoch, scope.token);
        if (rotated && rotated !== scope.token && getToken() === rotated) {
            scope.token = rotated;
            return true;
        }
        const refusalKey = JSON.stringify(scope.identity);
        if (_refusedRenewalFor === refusalKey) return false;
        const key = JSON.stringify([refreshUrl, scope.epoch, scope.identity, scope.token]);
        const result = await tryRefresh(baseUrl, refreshUrl, key, identityHeaders(scope), () => assertScope(scope, opts));
        // A concurrent request in this same scope can adopt the same refresh.
        if (result.accessToken && getToken() === result.accessToken && _identityEpoch === scope.epoch) scope.token = result.accessToken;
        assertScope(scope, opts);
        if (result.status === 409) {
            throw new ApiClientError({ code: "identity_changed", message: "Your sign-in changed. Refresh the page before continuing.",
                url: refreshUrl, method: "POST" });
        }
        if (result.ok && result.accessToken) {
            if (scope.identity && (result.userId !== scope.identity.userId
                || (result.tenantId ?? "") !== (scope.identity.tenantId ?? ""))) {
                throw new ApiClientError({ code: "identity_changed", message: "Your sign-in changed. Refresh the page before continuing.",
                    url: refreshUrl, method: "POST" });
            }
            if (scope.identity) {
                recordRotation(scope.epoch, scope.token, result.accessToken);
                // A sibling tab's renewal may have been adopted while this one was
                // queued: requests this tab started with THAT token are the same
                // sign-in too, and must follow on to the new token.
                const live = getToken();
                if (live && live !== scope.token) recordRotation(scope.epoch, live, result.accessToken);
            }
            setToken(result.accessToken);
            scope.token = result.accessToken;
        }
        if (!result.ok && (result.status === 401 || result.status === 403)) _refusedRenewalFor = refusalKey;
        if (!result.ok && result.status !== 401 && result.status !== 403) {
            // Only a refresh the server REJECTED means the session is gone. A
            // restart, a 5xx or a dropped/timed-out connection says nothing
            // about the refresh token, so keep the session and let the caller retry.
            throw new ApiClientError({ status: result.status, code: result.status ? "server_error" : "network_error",
                message: result.status ? "The server could not renew your session. Please try again."
                    : "Could not reach the server to renew your session. Please try again.",
                url: refreshUrl, method: "POST" });
        }
        return result.ok;
    }

    function guardResponseBody(res: Response, scope: RequestScope, opts: HttpRequestOptions): Response {
        // Existing binary/import callers read the body after requestRaw resolves.
        // Their identity must still match when that asynchronous read finishes.
        const guarded = <T>(read: () => Promise<T>) => async () => {
            assertScope(scope, opts);
            const value = await read();
            assertScope(scope, opts);
            return value;
        };
        res.blob = guarded(res.blob.bind(res));
        res.json = guarded(res.json.bind(res));
        res.text = guarded(res.text.bind(res));
        res.arrayBuffer = guarded(res.arrayBuffer.bind(res));
        res.formData = guarded(res.formData.bind(res));
        const clone = res.clone.bind(res);
        res.clone = () => { assertScope(scope, opts); return guardResponseBody(clone(), scope, opts); };
        return res;
    }

    async function raw<TBody = unknown>(opts: HttpRequestOptions<TBody>, scope = captureScope()) {
        const method = opts.method ?? "GET";
        const queryParams = opts.query ?? opts.params; // Support both query and params
        const url = buildUrl(baseUrl, opts.path, queryParams);
        if (_externalTokenProvider && !scope.identity && !identityExempt(opts.path, method)) {
            throw new ApiClientError({ code: "identity_unverified", message: "Please wait while your sign-in is checked, then try again.", url, method });
        }
        const headers: Record<string, string> = {};
        for (const [k, v] of Object.entries(opts.headers ?? {})) {
            if (v === undefined) continue;
            headers[k] = v;
        }

        Object.assign(headers, identityHeaders(scope));
        const token = scope.token;
        if (token && !headers.Authorization && !headers.authorization) {
            headers.Authorization = `Bearer ${token}`;
        }

        const rawBody = opts.body as unknown;
        let body: BodyInit | undefined;
        let isJson = false;
        if (rawBody !== undefined) {
            if (
                typeof rawBody === "string" ||
                rawBody instanceof FormData ||
                rawBody instanceof URLSearchParams ||
                rawBody instanceof Blob ||
                rawBody instanceof ArrayBuffer
            ) {
                body = rawBody;
            } else {
                body = JSON.stringify(rawBody);
                isJson = true;
            }
        }
        if (isJson && body && !headers["Content-Type"] && !headers["content-type"]) {
            headers["Content-Type"] = "application/json";
        }

        // Freeze request data before queuing, but begin its transport deadline
        // only after admission. Never hold this lock around a 401 retry loop.
        const execute = async () => {
            assertScope(scope, opts);
            const controller = new AbortController();
            const externalSignal = opts.signal;
            const onAbort = () => controller.abort(externalSignal?.reason);
            if (externalSignal) {
                if (externalSignal.aborted) onAbort();
                else externalSignal.addEventListener("abort", onAbort, { once: true });
            }

            const timeoutMs = opts.timeoutMs;
            const timeoutId =
                typeof timeoutMs === "number" && timeoutMs > 0
                    ? setTimeout(() => controller.abort(new Error("Timeout")), timeoutMs)
                    : undefined;

            const start = typeof performance !== "undefined" ? performance.now() : Date.now();
            const initBase: RequestInit = {
                method,
                headers,
                body,
                credentials: "include",
                signal: controller.signal,
            };

            try {
                let cur = { url, init: initBase };
                for (const interceptor of requestInterceptors) {
                    cur = await interceptor(cur);
                }
                assertScope(scope, opts);
                let res = await fetch(cur.url, cur.init);
                for (const interceptor of responseInterceptors) {
                    assertScope(scope, opts);
                    res = await interceptor(res);
                }
                assertScope(scope, opts);

                if (process.env.NODE_ENV === "development") {
                    const end = typeof performance !== "undefined" ? performance.now() : Date.now();
                    const ms = Math.round(end - start);
                    const safeHeaders = { ...headers };
                    if (safeHeaders.Authorization) safeHeaders.Authorization = "Bearer <redacted>";
                    console.debug(`[api] ${method} ${url} -> ${res.status} (${ms}ms)`, safeHeaders);
                }

                return res;
            } finally {
                if (timeoutId !== undefined) clearTimeout(timeoutId);
                if (externalSignal) externalSignal.removeEventListener("abort", onAbort);
            }
        };
        assertScope(scope, opts);
        return changesSessionCookies(opts.path, method)
            ? sessionRequest(baseUrl, url, execute, opts.signal) : execute();
    }

    async function request<TResponse = unknown, TBody = unknown>(opts: HttpRequestOptions<TBody>): Promise<TResponse> {
        const scope = awaitsIdentity(opts) ? await verifiedScope(opts) : captureScope();
        const method = opts.method ?? "GET";
        const queryParams = opts.query ?? opts.params; // Support both query and params
        const url = buildUrl(baseUrl, opts.path, queryParams);

        // Don't try to refresh the refresh endpoint itself — that would
        // recurse forever on a genuinely expired refresh token.
        const isRefreshCall = managesSession(opts.path);

        let res: Response;
        try {
            res = await raw(opts, scope);
            if (res.status === 401 && !isRefreshCall && !opts.skipAuthRefresh) {
                const refreshed = await refreshForScope(scope, opts);
                if (refreshed) {
                    res = await raw(opts, scope);
                }
            }
        } catch (err) {
            if (err instanceof ApiClientError) throw err;
            if (err instanceof DOMException && err.name === "AbortError") {
                throw new ApiClientError({ code: "aborted", message: "Request aborted", url, method });
            }
            if (err instanceof Error && err.message === "Timeout") {
                throw new ApiClientError({ code: "timeout", message: "Request timed out", url, method });
            }
            throw new ApiClientError({
                code: "network_error",
                message: networkErrorMessage(),
                url,
                method,
                details: err,
            });
        }

        if (!res.ok) {
            const retryAfterMs = res.status === 429 ? readRetryAfterMs(res) : undefined;
            const requestId = res.headers.get("x-request-id") ?? res.headers.get("x-correlation-id") ?? undefined;
            const body = await readBody(res);
            assertScope(scope, opts);

            // Canonical envelope from backend: { error: { code, message, details, request_id } }.
            // Falls back to the legacy { detail: string|dict } shape (FastAPI default)
            // for any endpoint that still raises HTTPException directly.
            const envelope =
                body && typeof body === "object" && "error" in (body as Record<string, unknown>)
                    ? ((body as { error?: unknown }).error as { code?: unknown; message?: unknown; details?: unknown } | undefined)
                    : undefined;
            const envelopeCode = typeof envelope?.code === "string" ? envelope.code : undefined;
            const envelopeMessage = typeof envelope?.message === "string" ? envelope.message : undefined;
            const envelopeDetails = envelope?.details;

            const legacyDetail =
                body && typeof body === "object" && "detail" in (body as Record<string, unknown>)
                    ? (body as { detail?: unknown }).detail
                    : undefined;
            const legacyMessage = typeof legacyDetail === "string" ? legacyDetail : undefined;
            const legacyRecord =
                legacyDetail && typeof legacyDetail === "object"
                    ? legacyDetail as Record<string, unknown>
                    : undefined;
            const legacyCodeValue = legacyRecord?.code ?? legacyRecord?.error;
            const legacyCode = typeof legacyCodeValue === "string" ? legacyCodeValue : undefined;
            const legacyObjectMessage = typeof legacyRecord?.message === "string" ? legacyRecord.message : undefined;
            const legacyObjectDetails = legacyRecord && "details" in legacyRecord
                ? legacyRecord.details
                : legacyDetail;

            const defaultCode =
                res.status === 401
                    ? "unauthorized"
                    : res.status === 403
                      ? "forbidden"
                      : res.status === 429
                        ? "rate_limited"
                        : res.status >= 500
                          ? "server_error"
                          : "http_error";

            const code = envelopeCode ?? legacyCode ?? defaultCode;
            const detailsForError = envelopeDetails ?? legacyObjectDetails ?? body;
            const message =
                (code === "validation_error" || !(envelopeMessage ?? legacyObjectMessage ?? legacyMessage)
                    ? fieldErrorMessage(res.status, detailsForError)
                    : undefined) ??
                envelopeMessage ?? legacyObjectMessage ?? legacyMessage ?? defaultMessageForStatus(res.status);

            // Single source of truth for token expiry — clear the
            // stored token, then fire the global session-expired
            // handler so EVERY caller path (react-query, manual
            // try/catch, fire-and-forget services) gets the same
            // redirect-to-login behaviour. The handler is
            // idempotent — parallel requests racing on 401 trigger
            // exactly one redirect.
            if (res.status === 401 && !opts.suppressAuthRedirect && !managesSession(opts.path)) {
                // Inside the fresh-login grace window, keep the bearer
                // token in storage — wiping it would force the next
                // call to use cookie-only auth even though localStorage
                // still has the valid JWT from /auth/login.
                if (!isWithinFreshLoginGrace()) {
                    try {
                        setToken(null);
                    } catch {
                        // ignore — clearing storage must not derail the throw
                    }
                }
                fireSessionExpired();
            }

            throw new ApiClientError({
                status: res.status,
                code,
                message,
                details: detailsForError,
                retryAfterMs,
                requestId,
                url,
                method,
            });
        }

        const ct = res.headers.get("content-type") ?? "";
        if (ct.includes("application/json")) {
            const result = await res.json();
            assertScope(scope, opts);
            return result as TResponse;
        }
        const result = await res.text();
        assertScope(scope, opts);
        return result as unknown as TResponse;
    }

    /**
     * Like {@link request} but returns the raw {@link Response} without
     * parsing — for binary endpoints (audio streams, file downloads) and
     * multipart responses the JSON-oriented `request` can't handle.
     *
     * Crucially it reuses the SAME auth (cookie + optional bearer) AND the
     * single-flight refresh-on-401 retry. Before this, the recordings audio
     * stream and CSV upload used bare `fetch()` calls that did NOT refresh,
     * so once the short-lived `talky_at` cookie rotated (~15 min) they 401'd
     * and surfaced as "Failed to load audio" / failed upload — even though
     * the cookie-auth backend was healthy. Routing them through here makes
     * them survive a rotated cookie exactly like every JSON call does.
     *
     * Throws {@link ApiClientError} on a non-OK response.
     */
    async function requestRaw<TBody = unknown>(opts: HttpRequestOptions<TBody>): Promise<Response> {
        const scope = awaitsIdentity(opts) ? await verifiedScope(opts) : captureScope();
        const method = opts.method ?? "GET";
        const url = buildUrl(baseUrl, opts.path, opts.query ?? opts.params);
        const isRefreshCall = managesSession(opts.path);

        let res: Response;
        try {
            res = await raw(opts, scope);
            if (res.status === 401 && !isRefreshCall && !opts.skipAuthRefresh) {
                const refreshed = await refreshForScope(scope, opts);
                if (refreshed) {
                    res = await raw(opts, scope);
                }
            }
        } catch (err) {
            if (err instanceof ApiClientError) throw err;
            if (err instanceof DOMException && err.name === "AbortError") {
                throw new ApiClientError({ code: "aborted", message: "Request aborted", url, method });
            }
            if (err instanceof Error && err.message === "Timeout") {
                throw new ApiClientError({ code: "timeout", message: "Request timed out", url, method });
            }
            throw new ApiClientError({
                code: "network_error",
                message: networkErrorMessage(),
                url,
                method,
                details: err,
            });
        }

        if (!res.ok) {
            const requestId = res.headers.get("x-request-id") ?? res.headers.get("x-correlation-id") ?? undefined;
            const defaultCode =
                res.status === 401
                    ? "unauthorized"
                    : res.status === 403
                      ? "forbidden"
                      : res.status === 429
                        ? "rate_limited"
                        : res.status >= 500
                          ? "server_error"
                          : "http_error";
            // Safe to consume the body here — the response is an error, so the
            // caller won't read it as binary. Surface the backend's detail
            // (e.g. CSV validation errors) instead of a generic status line.
            const body = await readBody(res);
            assertScope(scope, opts);
            if (res.status === 401 && !opts.suppressAuthRedirect && !managesSession(opts.path)) {
                if (!isWithinFreshLoginGrace()) {
                    try { setToken(null); } catch { /* Preserve the original failure. */ }
                }
                fireSessionExpired();
            }
            const envelope =
                body && typeof body === "object" && "error" in (body as Record<string, unknown>)
                    ? ((body as { error?: unknown }).error as { code?: unknown; message?: unknown; details?: unknown } | undefined)
                    : undefined;
            const envelopeCode = typeof envelope?.code === "string" ? envelope.code : undefined;
            const envelopeMessage = typeof envelope?.message === "string" ? envelope.message : undefined;
            const envelopeDetails = envelope?.details;
            const legacyDetail =
                body && typeof body === "object" && "detail" in (body as Record<string, unknown>)
                    ? (body as { detail?: unknown }).detail
                    : undefined;
            const legacyMessage = typeof legacyDetail === "string" ? legacyDetail : undefined;
            const legacyRecord =
                legacyDetail && typeof legacyDetail === "object"
                    ? legacyDetail as Record<string, unknown>
                    : undefined;
            const legacyCodeValue = legacyRecord?.code ?? legacyRecord?.error;
            const legacyCode = typeof legacyCodeValue === "string" ? legacyCodeValue : undefined;
            const legacyObjectMessage = typeof legacyRecord?.message === "string" ? legacyRecord.message : undefined;
            const legacyObjectDetails = legacyRecord && "details" in legacyRecord
                ? legacyRecord.details
                : legacyDetail;
            const rawCode = envelopeCode ?? legacyCode ?? defaultCode;
            const rawDetails = envelopeDetails ?? legacyObjectDetails ?? body;
            throw new ApiClientError({
                status: res.status,
                code: rawCode,
                message:
                    (rawCode === "validation_error" || !(envelopeMessage ?? legacyObjectMessage ?? legacyMessage)
                        ? fieldErrorMessage(res.status, rawDetails)
                        : undefined) ??
                    envelopeMessage ?? legacyObjectMessage ?? legacyMessage ?? defaultMessageForStatus(res.status),
                details: rawDetails,
                url,
                method,
                requestId,
            });
        }

        return guardResponseBody(res, scope, opts);
    }

    return {
        request,
        raw,
        requestRaw,
        setToken,
        getToken,
    };
}
