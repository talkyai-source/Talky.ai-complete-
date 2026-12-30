import { createContext, useContext, useEffect, useRef, useState, type ReactNode } from 'react';
import { api, type AdminUser, type LoginResponse } from './api';
import { adminLanding, canAccessAdminRoute } from './admin-routes';

const DUMMY_ADMIN_USER: AdminUser = { id: 'admin-001', email: 'admin@talky.ai', name: 'Admin User', role: 'super_admin' };
const USE_DUMMY_AUTH = import.meta.env.DEV && String(import.meta.env.VITE_USE_DUMMY_AUTH ?? '').toLowerCase() === 'true';
const TOKEN_KEY = 'admin_token';
const IDENTITY_KEY = 'talky.admin.identity.v1';
const FOREIGN_IDENTITY_KEY = 'talklee.auth.identity.v1';
const LOGOUT_PENDING_KEY = 'talky.admin.logout.pending';
// Written only after POST /auth/mfa/verify succeeded for this user in this
// browser. A session restored without it is signed out: the backend does not
// yet force platform admins through a second factor (BACKEND GAP G2).
export const MFA_MARKER_KEY = 'talky.admin.mfa.v1';
export const MFA_REQUIRED_MESSAGE = 'Staff accounts need two-step sign-in. Sign in again to set it up or to enter your code.';
export const TWO_STEP_ON_MESSAGE = 'Two-step sign-in is on. Sign in again with your password and a code from your app.';

/** What the authenticator app needs. The key is shown on this page only and is never stored. */
export interface TwoStepStart { picture: string | null; key: string }
const LOGOUT_UNCONFIRMED = 'Signed out of this Admin tab. Server sign-out could not be confirmed; your session may still be active elsewhere. Retrying signs out the account currently signed in in this browser.';

interface AuthState {
    user: AdminUser | null;
    isLoading: boolean;
    isAuthenticated: boolean;
    error: string | null;
    mfaChallenge: string | null;
    /** Set during the first staff sign-in, while the second step is being turned on. */
    twoStepSetup?: TwoStepStart | null;
    notice?: string | null;
    // True while `error` is the server's refusal of the email or password
    // (401 from /auth/login). There is no session to re-check in that case.
    signInRefused?: boolean;
}
interface AuthContextType extends AuthState {
    logoutRecoveryRequired: boolean;
    login: (email: string, password: string, turnstileToken?: string) => Promise<boolean>;
    verifyMfa: (value: string, recovery: boolean) => Promise<boolean>;
    cancelMfa: () => void;
    endTwoStepSetup: (result: 'on' | 'cancelled' | 'unknown') => Promise<void>;
    logout: () => Promise<void>;
    checkAuth: () => Promise<void>;
}
const AuthContext = createContext<AuthContextType | undefined>(undefined);
const anonymous = (error: string | null = null): AuthState => ({ user: null, isLoading: false, isAuthenticated: false, error, mfaChallenge: null });
function saved(key: string): string | null {
    try { return localStorage.getItem(key); } catch { return null; }
}
function save(key: string, value: string | null) {
    try { if (value === null) localStorage.removeItem(key); else localStorage.setItem(key, value); } catch { /* Cookie/in-memory authentication still works. */ }
}
/** Roles the route guard admits somewhere in the console must have completed 2FA. */
function mfaRequiredFor(role: string | undefined): boolean {
    return canAccessAdminRoute(adminLanding(role), role);
}
function mfaCompletedFor(userId: string): boolean {
    try {
        const marker = JSON.parse(saved(MFA_MARKER_KEY) ?? 'null') as { userId?: unknown } | null;
        return Boolean(marker && typeof marker.userId === 'string' && marker.userId === userId);
    } catch { return false; }
}

function twoStepStart(answer: { provisioning_uri?: unknown; qr_code?: unknown } | undefined): TwoStepStart | null {
    let key = '';
    try { key = new URL(String(answer?.provisioning_uri)).searchParams.get('secret') ?? ''; } catch { return null; }
    const picture = typeof answer?.qr_code === 'string' && answer.qr_code.startsWith('data:image/png;base64,') ? answer.qr_code : null;
    return key ? { picture, key } : null;
}

export function AuthProvider({ children }: { children: ReactNode }) {
    const [state, setState] = useState<AuthState>({ ...anonymous(), isLoading: true });
    const authOperation = useRef(0);
    const attemptPending = useRef(false);
    const needsIdentityCheck = useRef(false);
    const channel = useRef<BroadcastChannel | null>(null);
    const challengeRef = useRef<string | null>(null);
    // The operation that opened the setup page. Every other sign-in event starts a new operation and so closes it.
    const setupOperation = useRef(-1);
    const [logoutRecoveryRequired, setLogoutRecoveryRequired] = useState(() => Boolean(saved(LOGOUT_PENDING_KEY)));
    const logoutPending = useRef(logoutRecoveryRequired);
    const setLogoutPending = (pending: boolean) => {
        logoutPending.current = pending;
        setLogoutRecoveryRequired(pending);
    };
    const beginOperation = () => {
        const operation = ++authOperation.current;
        let session = api.getAuthGeneration();
        return {
            current: () => operation === authOperation.current && session === api.getAuthGeneration(),
            adoptToken: (token: string | null) => {
                if (token === null) api.invalidateIdentity(); else api.setToken(token);
                session = api.getAuthGeneration();
            },
        };
    };
    const broadcast = (kind: 'changed' | 'logout') => {
        const marker = { kind, nonce: crypto.randomUUID() };
        save(IDENTITY_KEY, JSON.stringify(marker));
        try { channel.current?.postMessage(marker); } catch { /* Storage marker is the fallback. */ }
    };

    const checkAuth = async () => {
        if (attemptPending.current || setupOperation.current === authOperation.current) return;
        try {
            const current = localStorage.getItem(TOKEN_KEY);
            if (current !== api.getToken()) api.setToken(current, false);
        } catch { /* Preserve the live in-memory token when storage is blocked. */ }
        const owner = beginOperation();
        if (USE_DUMMY_AUTH) { setState({ ...anonymous(), user: DUMMY_ADMIN_USER, isAuthenticated: true }); return; }
        if (logoutPending.current || saved(LOGOUT_PENDING_KEY)) {
            setLogoutPending(true); setState(anonymous(LOGOUT_UNCONFIRMED)); return;
        }
        // Cookie-only sessions are supported; /me proves the current authority.
        setState({ ...anonymous(), isLoading: true });
        try {
            const res = await api.verifyToken();
            if (!owner.current()) return;
            if (res.data?.valid && res.data.user) {
                if (mfaRequiredFor(res.data.user.role) && (!mfaCompletedFor(res.data.user.id) || res.data.user.mfa_verified === false)) {
                    // Restored without proof of a completed second factor, or the server
                    // itself knows this session never had one: end
                    // the server session too, and require a fresh 2FA sign-in.
                    const ended = api.logout(owner.current);
                    owner.adoptToken(null); api.expectIdentity(null); save(MFA_MARKER_KEY, null);
                    try { await ended; } catch { /* The local sign-out stands regardless. */ }
                    if (owner.current()) setState(anonymous(MFA_REQUIRED_MESSAGE));
                    return;
                }
                setState({ ...anonymous(), user: res.data.user, isAuthenticated: true }); return;
            }
            const status = res.error?.status;
            if (res.error && (res.error.code === 'SESSION_RENEWAL_UNAVAILABLE' || (status !== 401 && status !== 403 && status !== 409))) {
                setState(anonymous(`Could not verify your session (${res.error.message}). Retry when the service is available.`)); return;
            }
            owner.adoptToken(null);
            setState(anonymous(status === 409 ? 'Your signed-in account changed. Sign in again to continue.' : null));
        } catch (caught) {
            if (owner.current()) setState(anonymous(caught instanceof Error ? caught.message : 'Session verification is unavailable.'));
        }
    };

    const finishAttempt = () => {
        attemptPending.current = false;
        if (needsIdentityCheck.current) { needsIdentityCheck.current = false; void checkAuth(); }
    };

    const completeLogin = async (result: LoginResponse, owner: ReturnType<typeof beginOperation>): Promise<boolean> => {
        if (!owner.current()) return false;
        if (!result.access_token || !result.user_id) { setState(anonymous('Sign-in could not be confirmed. Please start again.')); return false; }
        owner.adoptToken(result.access_token);
        api.expectIdentity({ userId: result.user_id, tenantId: result.tenant_id });
        const verified = await api.verifyToken();
        if (!owner.current()) return false;
        if (!verified.data?.valid || !verified.data.user || verified.data.user.id !== result.user_id) {
            if ([401, 403, 409].includes(verified.error?.status ?? 0)) owner.adoptToken(null);
            setState(anonymous(`Sign-in identity could not be verified. ${verified.error?.message ?? 'Please start again.'}`)); return false;
        }
        setLogoutPending(false); save(LOGOUT_PENDING_KEY, null); challengeRef.current = null;
        setState({ ...anonymous(), user: verified.data.user, isAuthenticated: true });
        broadcast('changed'); return true;
    };

    const login = async (email: string, password: string, turnstileToken?: string): Promise<boolean> => {
        if (attemptPending.current) return false;
        if (!email.trim() || !password) { setState(anonymous('Please enter email and password')); return false; }
        attemptPending.current = true;
        api.invalidateIdentity();
        const owner = beginOperation();
        challengeRef.current = null;
        setState({ ...anonymous(), isLoading: true });
        try {
            if (USE_DUMMY_AUTH) { setState({ ...anonymous(), user: { ...DUMMY_ADMIN_USER, email }, isAuthenticated: true }); return true; }
            const res = await api.login(email.trim(), password, owner.current, turnstileToken);
            if (!owner.current()) return false;
            if (res.error || !res.data) {
                setState({ ...anonymous(res.error?.message ?? 'Sign-in could not be confirmed.'), signInRefused: res.error?.status === 401 });
                return false;
            }
            if (res.data.mfa_required) {
                if (!res.data.mfa_challenge_token) { setState(anonymous('The MFA challenge is missing. Please start sign-in again.')); return false; }
                challengeRef.current = res.data.mfa_challenge_token;
                setState({ ...anonymous(), mfaChallenge: res.data.mfa_challenge_token }); return false;
            }
            if (mfaRequiredFor(res.data.role)) {
                // A full session without a second factor never opens the console. It only
                // turns the second step on (Bearer in memory, never persisted), then ends.
                // An old proof from this browser must not let a reload or another tab in.
                save(MFA_MARKER_KEY, null);
                api.setToken(res.data.access_token || null, false);
                api.expectIdentity({ userId: res.data.user_id, tenantId: res.data.tenant_id });
                const setup = beginOperation();
                const started = await api.startTwoStep();
                if (!setup.current()) return false;
                const start = twoStepStart(started.data);
                if (!start) {
                    // The server already insists on a second step that this account does not have.
                    await endSetupSession(started.error?.code === 'PLATFORM_ADMIN_MFA_REQUIRED'
                        ? 'This account has no second step yet, and the server asks for one. Another staff member must first open the set-up under Emergency access, reason type platform admin lockout.'
                        : started.error?.message ?? MFA_REQUIRED_MESSAGE, null);
                    return false;
                }
                setupOperation.current = authOperation.current;
                setState({ ...anonymous(), twoStepSetup: start });
                return false;
            }
            return await completeLogin(res.data, owner);
        } catch (caught) {
            if (owner.current()) setState(anonymous(caught instanceof Error ? caught.message : 'Sign-in could not be confirmed.'));
            return false;
        } finally { finishAttempt(); }
    };

    const verifyMfa = async (value: string, recovery: boolean): Promise<boolean> => {
        const challenge = challengeRef.current;
        if (!challenge || attemptPending.current) return false;
        const factor = value.trim();
        if ((recovery && (!factor || factor.length > 128)) || (!recovery && !/^\d{6}$/.test(factor))) {
            setState((before) => ({ ...before, error: recovery ? 'Enter the full recovery code.' : 'Enter a six-digit authenticator code.' })); return false;
        }
        attemptPending.current = true;
        const owner = beginOperation();
        setState((before) => ({ ...before, isLoading: true, error: null }));
        try {
            const res = await api.verifyMfaChallenge(challenge, recovery ? { recovery_code: factor } : { code: factor }, owner.current);
            if (!owner.current()) return false;
            if (res.error || !res.data) {
                // Lost success may have consumed a one-use challenge/code. Never replay automatically.
                const uncertain = !res.error?.sessionRequestNotSent
                    && (!res.error?.status || res.error.status >= 500 || res.error.code === 'INVALID_RESPONSE');
                if (uncertain) challengeRef.current = null;
                setState({ ...anonymous(uncertain
                    ? 'MFA completion could not be confirmed. Start sign-in again; a recovery code may already have been used.'
                    : res.error?.message ?? 'MFA verification failed. Use a new code or start sign-in again.'), mfaChallenge: uncertain ? null : challenge });
                return false;
            }
            challengeRef.current = null;
            // The second factor is complete for this user in this browser.
            if (res.data.user_id) save(MFA_MARKER_KEY, JSON.stringify({ userId: res.data.user_id }));
            return await completeLogin(res.data, owner);
        } catch {
            if (owner.current()) {
                challengeRef.current = null;
                setState(anonymous('MFA completion could not be confirmed. Start sign-in again; a recovery code may already have been used.'));
            }
            return false;
        } finally { finishAttempt(); }
    };
    /** Ends the server session that was only good for the setup, whatever came of it. */
    const endSetupSession = async (error: string | null, notice: string | null) => {
        const refusal = beginOperation();
        const ended = api.logout(refusal.current);
        refusal.adoptToken(null); api.expectIdentity(null); save(MFA_MARKER_KEY, null);
        try { await ended; } catch { /* The local end stands regardless. */ }
        if (refusal.current()) setState({ ...anonymous(error), notice });
    };
    const endTwoStepSetup = async (result: 'on' | 'cancelled' | 'unknown') => {
        if (setupOperation.current !== authOperation.current) return;
        await endSetupSession(result === 'on' ? null : result === 'cancelled' ? MFA_REQUIRED_MESSAGE
            : 'It could not be confirmed that two-step sign-in is on. Sign in again: if you are asked for a code, it is on. Then make new recovery codes on the website, page Security.',
        result === 'on' ? TWO_STEP_ON_MESSAGE : null);
    };
    const cancelMfa = () => {
        if (attemptPending.current) return;
        authOperation.current += 1; challengeRef.current = null; setState(anonymous());
    };

    const logout = async () => {
        if (attemptPending.current) return;
        attemptPending.current = true;
        const owner = beginOperation();
        // Capture credentials before masking local data. Admit no new login while
        // this response could still clear the browser's auth cookies.
        const request = USE_DUMMY_AUTH ? Promise.resolve({ data: {} }) : api.logout(owner.current);
        owner.adoptToken(null); api.expectIdentity(null); challengeRef.current = null;
        setLogoutPending(true); save(LOGOUT_PENDING_KEY, 'unconfirmed');
        setState({ ...anonymous(), isLoading: true }); broadcast('logout');
        try {
            const result = await request;
            if (!owner.current()) return;
            if ('error' in result && result.error) setState(anonymous(result.error.sessionRequestNotSent
                ? result.error.code === 'SESSION_COORDINATION_TIMEOUT'
                    ? 'Signed out of this Admin tab. Server sign-out was not sent because another browser session update is still running. Your server session may still be active. Wait for that update to finish, then retry. Retrying signs out the account currently signed in in this browser.'
                    : 'Signed out of this Admin tab. Server sign-out was not sent because browser session coordination is unavailable. Your server session may still be active. Restore session support in this browser, then retry. Retrying signs out the account currently signed in in this browser.'
                : LOGOUT_UNCONFIRMED));
            else { setLogoutPending(false); save(LOGOUT_PENDING_KEY, null); setState(anonymous()); }
        } catch { if (owner.current()) setState(anonymous(LOGOUT_UNCONFIRMED)); }
        finally { finishAttempt(); }
    };

    useEffect(() => api.onUnauthorized(() => {
        authOperation.current += 1; challengeRef.current = null;
        setState(anonymous('Your session has expired, changed, or was revoked. Please sign in again.'));
    }), []);
    useEffect(() => api.onAuthorityUnavailable((message) => {
        authOperation.current += 1; challengeRef.current = null;
        setState(anonymous(`Could not verify your current permissions (${message}). Retry when the service is available.`));
    }), []);
    useEffect(() => api.onSessionRefreshed((role, authorityChanged) => {
        if (authorityChanged) {
            authOperation.current += 1;
            setState({ ...anonymous(), isLoading: true });
            needsIdentityCheck.current = attemptPending.current;
            if (!attemptPending.current) void checkAuth();
        } else setState((before) => before.user ? { ...before, user: { ...before.user, role } } : before);
        // eslint-disable-next-line react-hooks/exhaustive-deps -- Reverification uses current API/ref authority.
    }), []);
    useEffect(() => {
        const seen = new Set<string>();
        const receive = (marker: unknown, foreign = false) => {
            if (!marker || typeof marker !== 'object') return;
            const value = marker as { kind?: unknown; nonce?: unknown };
            if (!['changed', 'logout'].includes(String(value.kind)) || typeof value.nonce !== 'string' || seen.has(value.nonce)) return;
            seen.add(value.nonce); if (seen.size > 100) seen.delete(seen.values().next().value!);
            authOperation.current += 1; challengeRef.current = null;
            // Another app has changed the shared cookies. Retire our persisted
            // bearer too, or checkAuth would reload it before cookie verification.
            // An own-app marker must preserve the sibling's newly stored bearer.
            api.invalidateIdentity(foreign);
            setLogoutPending(value.kind === 'logout');
            setState({ ...anonymous(), isLoading: value.kind === 'changed' });
            needsIdentityCheck.current = value.kind === 'changed' && attemptPending.current;
            if (value.kind === 'changed' && !attemptPending.current) void checkAuth();
        };
        const onStorage = (event: StorageEvent) => {
            if (event.key === TOKEN_KEY) {
                if (event.newValue === api.getToken()) return;
                // A sibling tab renewed the token of the account shown here: keep the page.
                if (api.adoptSiblingToken(event.newValue)) return;
                authOperation.current += 1; challengeRef.current = null; api.setToken(event.newValue, false);
                setLogoutPending(!event.newValue);
                setState({ ...anonymous(), isLoading: Boolean(event.newValue) });
                needsIdentityCheck.current = Boolean(event.newValue) && attemptPending.current;
                if (event.newValue && !attemptPending.current) void checkAuth();
            } else if (event.key === IDENTITY_KEY || event.key === FOREIGN_IDENTITY_KEY) {
                try { receive(JSON.parse(event.newValue ?? 'null'), event.key === FOREIGN_IDENTITY_KEY); } catch { /* Ignore malformed markers. */ }
            } else if (event.key === null) receive({ kind: 'logout', nonce: crypto.randomUUID() });
        };
        window.addEventListener('storage', onStorage);
        let foreignChannel: BroadcastChannel | null = null;
        if (typeof window.BroadcastChannel === 'function') {
            try {
                channel.current = new window.BroadcastChannel(IDENTITY_KEY);
                channel.current.onmessage = (event) => receive(event.data);
            } catch { /* Storage markers remain available when channels are denied. */ }
            try {
                foreignChannel = new window.BroadcastChannel(FOREIGN_IDENTITY_KEY);
                foreignChannel.onmessage = (event) => receive(event.data, true);
            } catch { /* Do not relay foreign markers or copy another app's bearer. */ }
        }
        void checkAuth();
        return () => {
            authOperation.current += 1; window.removeEventListener('storage', onStorage);
            channel.current?.close(); channel.current = null;
            foreignChannel?.close();
        };
        // eslint-disable-next-line react-hooks/exhaustive-deps -- Initial subscriptions use API/ref ownership, never captured user authority.
    }, []);

    return <AuthContext.Provider value={{ ...state, logoutRecoveryRequired, login, verifyMfa, cancelMfa, endTwoStepSetup, logout, checkAuth }}>{children}</AuthContext.Provider>;
}

// eslint-disable-next-line react-refresh/only-export-components -- Provider and consumer share the same context.
export function useAuth() {
    const context = useContext(AuthContext);
    if (context === undefined) throw new Error('useAuth must be used within an AuthProvider');
    return context;
}
