import { normalizeMinutesAllowance } from "@/lib/minutes-allowance";
import { z } from "zod";
import { createHttpClient, ApiClientError, resetSessionExpiredLatch, type RequestIdentity } from "@/lib/http-client";
import { apiBaseUrl } from "@/lib/env";

/* ------------------------------------------------------------------ */
/*  Response Schemas                                                   */
/* ------------------------------------------------------------------ */

export const LoginResponseSchema = z
    .object({
        access_token: z.string(),
        token_type: z.string().optional(),
        user_id: z.string(),
        tenant_id: z.string().nullish(),
        email: z.string().email(),
        role: z.string(),
        business_name: z.string().optional().nullable(),
        minutes_remaining: z.number().int().nonnegative().nullable().optional(),
        minutes_state: z.enum(["known", "unlimited", "unavailable"]).optional(),
        message: z.string().optional(),
        mfa_required: z.boolean().optional(),
        mfa_challenge_token: z.string().optional().nullable(),
    })
    .passthrough()
    .transform((v) => ({
        access_token: v.access_token,
        token_type: v.token_type ?? "bearer",
        user_id: v.user_id,
        ...(v.tenant_id ? { tenant_id: v.tenant_id } : {}),
        email: v.email,
        role: v.role,
        business_name: v.business_name ?? undefined,
        ...normalizeMinutesAllowance(v),
        message: v.message ?? "",
        mfa_required: v.mfa_required ?? false,
        mfa_challenge_token: v.mfa_challenge_token ?? undefined,
    }));

export type LoginResponse = z.infer<typeof LoginResponseSchema>;

export const SignupStartResponseSchema = z
    .object({
        message: z.string(),
        expires_in_minutes: z.number(),
        email: z.string().email(),
    })
    .passthrough();
export type SignupStartResponse = z.infer<typeof SignupStartResponseSchema>;

export const SignupVerifyCodeResponseSchema = z
    .object({
        message: z.string(),
        email: z.string().email(),
    })
    .passthrough();
export type SignupVerifyCodeResponse = z.infer<typeof SignupVerifyCodeResponseSchema>;

export const SignupCompleteResponseSchema = LoginResponseSchema;
export type SignupCompleteResponse = LoginResponse;

export const VerifyOtpResponseSchema = z
    .object({
        access_token: z.string(),
        refresh_token: z.string(),
        user_id: z.string(),
        email: z.string().email(),
        message: z.string().optional(),
    })
    .passthrough();
export type VerifyOtpResponse = z.infer<typeof VerifyOtpResponseSchema>;

export const MeResponseSchema = z
    .object({
        id: z.string(),
        email: z.string().email(),
        name: z.string().optional().nullable(),
        business_name: z.string().optional().nullable(),
        account_timezone: z.string().nullable().transform(value => value ?? undefined).optional(),
        privacy_notice_dismissed_versions: z.array(z.string()).optional(),
        privacy_notice_dismissals_available: z.boolean().optional(),
        role: z.string(),
        minutes_remaining: z.number().int().nonnegative().nullable().optional(),
        minutes_state: z.enum(["known", "unlimited", "unavailable"]).optional(),
        // Admin / suspension fields populated when the user has elevated
        // permissions or the tenant/partner is in a non-active state.
        // All optional — missing fields just mean "not suspended" /
        // "no admin scope". Used by SuspensionStateProvider.
        partner_id: z.string().optional().nullable(),
        tenant_id: z.string().optional().nullable(),
        partner_status: z.string().optional().nullable(),
        tenant_status: z.string().optional().nullable(),
        suspended_scope: z.string().optional().nullable(),
        suspension_reason: z.string().optional().nullable(),
        suspended_at: z.string().optional().nullable(),
        // One account state for the banner (3.6); a missing value means active.
        account_state: z.string().nullable().transform(value => value ?? undefined).optional(),
        account_state_reason: z.string().nullable().transform(value => value ?? undefined).optional(),
    })
    .passthrough()
    .transform((v) => ({
        ...v,
        ...normalizeMinutesAllowance(v),
        name: v.name ?? undefined,
        business_name: v.business_name ?? undefined,
        partner_id: v.partner_id ?? undefined,
        tenant_id: v.tenant_id ?? undefined,
        partner_status: v.partner_status ?? undefined,
        tenant_status: v.tenant_status ?? undefined,
        suspended_scope: v.suspended_scope ?? undefined,
        suspension_reason: v.suspension_reason ?? undefined,
        suspended_at: v.suspended_at ?? undefined,
    }));

export type MeResponse = z.infer<typeof MeResponseSchema>;

export const AccountTimezoneResponseSchema = z
    .object({
        reporting_timezone: z.string().nullable().optional(),
        account_timezone: z.string().nullable().optional(),
    })
    .passthrough();

export type AccountTimezoneResponse = z.infer<typeof AccountTimezoneResponseSchema>;

export const ChangePasswordResponseSchema = z
    .object({
        detail: z.string(),
    })
    .passthrough();

export type ChangePasswordResponse = z.infer<typeof ChangePasswordResponseSchema>;

export type CallTerminationStatus = "none" | "requested" | "confirmed" | "failed";

export interface LiveCallItem {
    id: string;
    talklee_call_id?: string | null;
    to_number: string;
    status: string;
    started_at?: string | null;
    answered_at?: string | null;
    ended_at?: string | null;
    duration_seconds?: number | null;
    outcome?: string | null;
    campaign_id?: string | null;
    campaign_name?: string | null;
    lead_id?: string | null;
    caller_id?: string | null;
    direction?: "inbound" | "outbound";
    caller_ani?: string | null;
    called_did?: string | null;
    admission_status?: string | null;
    consent_status?: string | null;
    processing_status?: string | null;
    termination_status?: CallTerminationStatus;
    termination_requested_at?: string | null;
    termination_error?: string | null;
    provider_hangup_requested?: boolean | null;
    provider_hangup_confirmed?: boolean;
}

export const HangupCallResponseSchema = z.object({
    status: z.enum(["confirmed", "requested", "failed", "already_terminal"]),
    call_id: z.string(),
    call_status: z.string(),
    termination_status: z.enum(["none", "requested", "confirmed", "failed"]),
    provider_hangup_requested: z.boolean(),
    provider_hangup_confirmed: z.boolean(),
    provider_hangup_error: z.string().nullable(),
});

export type HangupCallResponse = z.infer<typeof HangupCallResponseSchema>;

/* ------------------------------------------------------------------ */
/*  API Client                                                         */
/* ------------------------------------------------------------------ */

/**
 * AH-Phase-B: the singleton HttpClient instance shared by every
 * browser-side API wrapper (api.ts, backend-api.ts, dashboard-api.ts,
 * ai-options-api.ts, extended-api.ts, …). Single-flight refresh dedup,
 * the fresh-login grace window, and the session-expired latch are all
 * PER-INSTANCE state — without sharing, simultaneous 401s from two
 * wrappers each fire /auth/refresh in parallel and the second
 * response can clobber the first's token write. AuthContext's
 * setTokenProvider() callback (Phase 2 of the universal-auth-state
 * plan) attaches to this one instance, so token rotation is
 * automatically picked up everywhere.
 *
 * Lazy-initialised on first read so apiBaseUrl() is resolved AFTER
 * any env-var bootstrap has run.
 */
let _sharedHttpClient: ReturnType<typeof createHttpClient> | undefined;

export function sharedHttpClient() {
    if (!_sharedHttpClient) {
        _sharedHttpClient = createHttpClient({ baseUrl: apiBaseUrl() });
    }
    return _sharedHttpClient;
}

/* ---------- Campaign knowledge (vectorless RAG) types ---------- */

export type KnowledgeMode = "none" | "inline" | "map_retrieve" | "retrieve";

/** A durable outbound placement or inbound processing issue (GET /calls/issues). */
export interface CallIssue {
    job_id: string;
    phone_number: string;
    campaign_id?: string | null;
    campaign_name?: string | null;
    status: string;
    reason_code?: string | null;
    category?: string | null;
    title: string;
    suggestion: string;
    severity: "error" | "warning" | "info";
    stage: string;
    attempts: number;
    updated_at?: string | null;
    /** Stable outbound block code (e.g. `schedule_outside_window`); absent on inbound. */
    block_code?: string | null;
    /** The dialer's plain-language reason this call was not placed. */
    block_message?: string | null;
    /** When the call becomes eligible again, if the server can compute it. */
    next_eligible_at?: string | null;
}

export interface RejectedInboundCallItem {
    id: string;
    source: "pre_row" | "call";
    occurred_at: string;
    status: "denied" | "after_hours";
    reason: string;
    provider?: string | null;
    provider_call_id?: string | null;
    caller_ani?: string | null;
    called_did?: string | null;
    campaign_id?: string | null;
    campaign_name?: string | null;
    inbound_config_id?: string | null;
    assignment_id?: string | null;
}

export interface RejectedInboundCallsResponse {
    items: RejectedInboundCallItem[];
    page: number;
    page_size: number;
    total: number;
    server_time: string;
}

export interface KnowledgeNode {
    id: string;
    parent_id: string | null;
    depth: number;
    path: string;
    position: number;
    heading: string;
    content?: string | null;
    summary?: string | null;
    voice_answer?: string | null;
    keywords?: string[] | null;
    example_questions?: string[] | null;
    priority: number;
    hit_count: number;
    enabled: boolean;
    children: KnowledgeNode[];
}

export interface KnowledgeSource {
    id: string;
    filename?: string | null;
    token_count: number;
    version: number;
    status: "processing" | "ready" | "failed";
    error?: string | null;
    created_at: string;
}

export interface CampaignKnowledge {
    campaign_id: string;
    knowledge_mode: KnowledgeMode | string | null;
    sources: KnowledgeSource[];
    tree: KnowledgeNode[];
}

export interface KnowledgeIngestResult {
    source_id: string;
    node_count: number;
    token_count: number;
    mode: KnowledgeMode | string;
}

export interface KnowledgeHit {
    id: string;
    heading?: string | null;
    voice_answer?: string | null;
    summary?: string | null;
    fts?: number | null;
    sim?: number | null;
}

export const KnowledgeTestResponseSchema = z.object({
    query: z.string(),
    // Legacy raw candidates are retained for compatibility, never used as
    // factual admission or as a fallback for missing evidence.
    hits: z.array(z.object({
        id: z.string(), heading: z.string().nullish(),
        voice_answer: z.string().nullish(), summary: z.string().nullish(),
        fts: z.number().finite().nullish(), sim: z.number().finite().nullish(),
    })),
    evidence: z.object({
        status: z.enum(["matched", "weak_match", "no_match"]),
        passages: z.array(z.object({
            node_id: z.string(), version: z.string().nullable(),
            source_id: z.string().nullable(), source_version: z.number().int().positive().nullable(),
            text: z.string().min(1), coverage: z.number().finite().min(0).max(1).nullable(),
        })),
        text: z.string(),
    }).refine((evidence) => (
        (evidence.status === "no_match" ? evidence.passages.length === 0 : evidence.passages.length > 0)
        && evidence.text === evidence.passages.map((passage) => passage.text).join("\n")
        && (evidence.status !== "matched" || evidence.passages.every((passage) => passage.coverage !== null))
    ), "Inconsistent knowledge evidence"),
});

export type KnowledgeTestResponse = z.infer<typeof KnowledgeTestResponseSchema>;

class ApiClient {
    private client() {
        return sharedHttpClient();
    }

    private parseOrThrow<T>(
        schema: { safeParse: (v: unknown) => { success: true; data: T } | { success: false } },
        data: unknown,
        meta: { url: string; method: "GET" | "POST" | "PUT" | "PATCH" | "DELETE" },
    ) {
        const parsed = schema.safeParse(data);
        if (parsed.success) return parsed.data;
        throw new ApiClientError({
            code: "invalid_response",
            message: "Invalid response format",
            url: meta.url,
            method: meta.method,
            details: data,
        });
    }

    setToken(token: string) {
        this.client().setToken(token);
        // A fresh token re-arms the http-client's session-expired
        // latch.  Without this, login → expire → login → expire only
        // bounces to /auth/login on the FIRST expiry of the process.
        resetSessionExpiredLatch();
    }

    clearToken() {
        this.client().setToken(null);
    }

    /**
     * Generic escape hatch for raw requests that don't (yet) have a
     * dedicated method on this class. Phase 5 of the universal-auth-state
     * refactor uses this so the React-Query hook files (billing-api,
     * telephony-api) can delegate one-liner fetches through the shared
     * client without each duplicating auth-header injection,
     * refresh-on-401, single-flight refresh dedup, or the
     * session-expired latch.
     */
    request<T>(opts: import("@/lib/http-client").HttpRequestOptions): Promise<T> {
        return this.client().request(opts) as Promise<T>;
    }

    /* ---------- Auth ---------- */

    /**
     * Login.
     *
     * Two-mode signature to satisfy both flows:
     *  - `login(email, password)` — classic password auth (auth-context).
     *  - `login(email)`           — passwordless / OTP-trigger used by the
     *                                registration flow's "resend code" path.
     *
     * The backend decides which path it serves based on whether
     * `password` is in the body.
     *
     * `turnstileToken` is the Cloudflare Turnstile token (QA F4-12); the
     * backend reads it from the body as `turnstile_token`.
     */
    async login(
        email: string,
        password?: string,
        options?: { signal?: AbortSignal; ownsOperation?: () => boolean; turnstileToken?: string }
    ): Promise<LoginResponse> {
        const path = "/auth/login";
        const method = "POST" as const;
        const body: Record<string, string> = { email };
        if (password !== undefined) {
            body.password = password;
        }
        if (options?.turnstileToken) {
            body.turnstile_token = options.turnstileToken;
        }
        const data = await this.client().request({
            path,
            method,
            body,
            signal: options?.signal,
            ownsOperation: options?.ownsOperation,
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(LoginResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    /**
     * Email OTP verification — used by the registration flow's
     * "Enter the 6-digit code we sent" step. Returns access/refresh
     * tokens on success.
     */
    async verifyOtp(email: string, token: string): Promise<VerifyOtpResponse> {
        const path = "/auth/verify-otp";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: { email, token },
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(VerifyOtpResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    /**
     * Two-step signup, step 1: send name/business/email; backend emails a 6-digit code.
     * No password, no plan_id — plan is hardcoded to "free" server-side.
     */
    async signupStart(
        name: string,
        businessName: string,
        email: string,
        turnstileToken?: string,
    ): Promise<SignupStartResponse> {
        const path = "/auth/signup/start";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: {
                name,
                business_name: businessName,
                email,
                ...(turnstileToken ? { turnstile_token: turnstileToken } : {}),
            },
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(SignupStartResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    /**
     * Two-step signup, step 1.5: check the code without consuming it.
     * Used to gate the password screen behind a correct code.
     */
    async signupVerifyCode(email: string, code: string): Promise<SignupVerifyCodeResponse> {
        const path = "/auth/signup/verify-code";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: { email, code },
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(SignupVerifyCodeResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    /**
     * Two-step signup, step 2: send code + password + confirm_password.
     * Backend creates the account on plan_id="free", returns an auth token.
     */
    async signupComplete(
        email: string,
        code: string,
        password: string,
        confirmPassword: string,
        legal: { termsVersion?: string; privacyVersion?: string } = {},
    ): Promise<SignupCompleteResponse> {
        const path = "/auth/signup/complete";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: {
                email, code, password, confirm_password: confirmPassword,
                ...(legal.termsVersion && legal.privacyVersion
                    ? { terms_version: legal.termsVersion, privacy_version: legal.privacyVersion }
                    : {}),
            },
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(SignupCompleteResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    // With accessToken, checks that exact credential (an emailed callback
    // link) without falling back to the browser's current refresh cookie.
    async getMe(accessToken?: string): Promise<MeResponse> {
        const path = "/auth/me";
        const method = "GET" as const;
        const data = await this.client().request({
            path, method, timeoutMs: 12_000, suppressAuthRedirect: true,
            ...(accessToken ? { headers: { Authorization: `Bearer ${accessToken}` }, skipAuthRefresh: true } : {}),
        });
        const me = this.parseOrThrow(MeResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
        // Older backends omit this list. Once the profile arrives, the local dismissal applies.
        return { ...me, privacy_notice_dismissed_versions: me.privacy_notice_dismissed_versions ?? [] };
    }

    async updateMe(input: { name?: string; business_name?: string }): Promise<MeResponse> {
        const path = "/auth/me";
        const method = "PATCH" as const;
        const data = await this.client().request({
            path,
            method,
            body: input,
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(MeResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    /** Sets the account's reporting timezone (report dates only, never calling hours). Tenant admins only. */
    async updateAccountTimezone(timezone: string): Promise<AccountTimezoneResponse> {
        const path = "/auth/account/timezone";
        const method = "PUT" as const;
        const data = await this.client().request({
            path,
            method,
            body: { timezone },
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(AccountTimezoneResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    async changePassword(oldPassword: string, newPassword: string): Promise<ChangePasswordResponse> {
        const path = "/auth/change-password";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            suppressAuthRedirect: true,
            body: {
                old_password: oldPassword,
                new_password: newPassword,
            },
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(ChangePasswordResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    async logout(expectedIdentity?: RequestIdentity): Promise<void> {
        // AuthContext clears local state for this specific logout attempt.
        // A late API response must never clear a newer session.
        await this.client().request({ path: "/auth/logout", method: "POST", timeoutMs: 12_000,
            headers: expectedIdentity ? { "X-Talky-Expected-User": expectedIdentity.userId,
                "X-Talky-Expected-Tenant": expectedIdentity.tenantId ?? "" } : undefined });
    }

    async health(): Promise<{ status: string }> {
        const path = "/health";
        // 8s, not 2.5s: the dashboard is used over long-haul links where RTT +
        // TLS alone can exceed 2.5s under congestion — a tight timeout makes
        // the health pill scream "Down" while the server is fine.
        return this.client().request({ path, method: "GET", timeoutMs: 8000 });
    }

    /* ---------- MFA (Multi-Factor Authentication) ---------- */

    async getMfaStatus(): Promise<{
        enabled: boolean;
        verified_at: string | null;
        recovery_codes_remaining: number;
    }> {
        const path = "/auth/mfa/status";
        const method = "GET" as const;
        const data = await this.client().request({ path, method, timeoutMs: 10_000 });
        return z.object({
            enabled: z.boolean(),
            verified_at: z.string().nullable(),
            recovery_codes_remaining: z.number(),
        }).parse(data);
    }

    async setupMfa(): Promise<{
        provisioning_uri: string;
        qr_code: string;
        issuer: string;
        account: string;
    }> {
        const path = "/auth/mfa/setup";
        const method = "POST" as const;
        const data = await this.client().request({ path, method, timeoutMs: 10_000 });
        return z.object({
            provisioning_uri: z.string(),
            qr_code: z.string(),
            issuer: z.string(),
            account: z.string(),
        }).parse(data);
    }

    async confirmMfa(code: string): Promise<{
        enabled: boolean;
        recovery_codes: string[];
        recovery_codes_count: number;
        message: string;
    }> {
        const path = "/auth/mfa/confirm";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: { code },
            timeoutMs: 10_000,
        });
        return z.object({
            enabled: z.boolean(),
            recovery_codes: z.array(z.string()),
            recovery_codes_count: z.number(),
            message: z.string(),
        }).parse(data);
    }

    async verifyMfaChallenge(
        challengeToken: string,
        code?: string,
        recoveryCode?: string,
        options?: { signal?: AbortSignal; ownsOperation?: () => boolean }
    ): Promise<LoginResponse> {
        const path = "/auth/mfa/verify";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            signal: options?.signal,
            ownsOperation: options?.ownsOperation,
            body: {
                challenge_token: challengeToken,
                ...(code ? { code } : {}),
                ...(recoveryCode ? { recovery_code: recoveryCode } : {}),
            },
            timeoutMs: 10_000,
        });
        return this.parseOrThrow(LoginResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    async disableMfa(password: string): Promise<{ detail: string }> {
        const path = "/auth/mfa/disable";
        const method = "POST" as const;
        return this.client().request({
            path,
            method,
            suppressAuthRedirect: true,
            body: { password },
            timeoutMs: 10_000,
        });
    }

    async regenerateRecoveryCodes(code: string): Promise<{
        recovery_codes: string[];
        recovery_codes_count: number;
        message: string;
    }> {
        const path = "/auth/mfa/recovery-codes/regenerate";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            suppressAuthRedirect: true,
            body: { code },
            timeoutMs: 10_000,
        });
        return z.object({
            recovery_codes: z.array(z.string()),
            recovery_codes_count: z.number(),
            message: z.string(),
        }).parse(data);
    }

    /* ---------- Sessions ---------- */

    async getActiveSessions(): Promise<{ sessions: Array<{
        id: string;
        ip_address: string;
        user_agent: string | null;
        created_at: string;
        last_active_at: string;
        is_current: boolean;
        device_info: Record<string, unknown> | null;
    }>; total: number }> {
        const path = "/sessions/active";
        const method = "GET" as const;
        return this.client().request({ path, method, timeoutMs: 10_000 });
    }

    async revokeSession(sessionId: string): Promise<{ detail: string }> {
        const path = `/sessions/${sessionId}`;
        const method = "DELETE" as const;
        return this.client().request({ path, method, timeoutMs: 10_000 });
    }

    async getSessionSecurityStatus(): Promise<{
        session_valid: boolean;
        mfa_verified: boolean;
        ip_match: boolean;
        fingerprint_match: boolean;
    }> {
        const path = "/sessions/security-status";
        const method = "GET" as const;
        return this.client().request({ path, method, timeoutMs: 10_000 });
    }

    /* ---------- Live calls (Track B) ---------- */

    /**
     * Snapshot of currently-in-flight calls + recently-ended ones.
     * Designed to be polled every 1-2s by the live panel — the backend
     * intentionally keeps the shape lean so frequent polling is cheap.
     */
    async listLiveCalls(input?: {
        campaignId?: string;
        direction?: "inbound" | "outbound";
        recentWindowSeconds?: number;
    }): Promise<{
        items: LiveCallItem[];
        server_time: string;
    }> {
        const path = "/calls/live";
        const query: Record<string, string | number> = {};
        if (input?.campaignId) query.campaign_id = input.campaignId;
        if (input?.direction) query.direction = input.direction;
        if (input?.recentWindowSeconds !== undefined) query.recent_window_seconds = input.recentWindowSeconds;
        const data = await this.client().request({
            path,
            method: "GET",
            query,
            timeoutMs: 8_000,
        });
        return data as {
            items: LiveCallItem[];
            server_time: string;
        };
    }

    /** Durable inbound denials, including calls received after business hours. */
    async listRejectedInboundCalls(input?: {
        campaignId?: string;
        page?: number;
        pageSize?: number;
    }): Promise<RejectedInboundCallsResponse> {
        const query: Record<string, string | number> = {};
        if (input?.campaignId) query.campaign_id = input.campaignId;
        if (input?.page !== undefined) query.page = input.page;
        if (input?.pageSize !== undefined) query.page_size = input.pageSize;
        const data = await this.client().request({
            path: "/calls/rejected",
            method: "GET",
            query,
            timeoutMs: 8_000,
        });
        return data as RejectedInboundCallsResponse;
    }

    /** Hang up a single in-flight call from the live panel (operator action). */
    async hangupCall(callId: string): Promise<HangupCallResponse> {
        const data = await this.client().request({
            path: `/calls/${callId}/hangup`,
            method: "POST",
            timeoutMs: 8_000,
        });
        return HangupCallResponseSchema.parse(data);
    }

    /** Recent durable call issues, selected from the direction's real source. */
    async listCallIssues(input?: {
        campaignId?: string;
        windowMinutes?: number;
        direction?: "inbound" | "outbound";
    }): Promise<{
        items: CallIssue[];
        server_time: string;
    }> {
        const query: Record<string, string | number> = {};
        if (input?.campaignId) query.campaign_id = input.campaignId;
        if (input?.windowMinutes !== undefined) query.window_minutes = input.windowMinutes;
        if (input?.direction) query.direction = input.direction;
        const data = await this.client().request({
            path: "/calls/issues",
            method: "GET",
            query,
            timeoutMs: 8_000,
        });
        return data as { items: CallIssue[]; server_time: string };
    }

    /* ---------- Campaign knowledge (vectorless RAG) ---------- */

    async getCampaignKnowledge(campaignId: string): Promise<CampaignKnowledge> {
        const data = await this.client().request({
            path: `/campaigns/${campaignId}/knowledge`,
            method: "GET",
            timeoutMs: 12_000,
        });
        return data as CampaignKnowledge;
    }

    async uploadCampaignKnowledge(
        campaignId: string,
        file: File,
    ): Promise<KnowledgeIngestResult> {
        const form = new FormData();
        form.append("file", file);
        const data = await this.client().request({
            path: `/campaigns/${campaignId}/knowledge`,
            method: "POST",
            body: form,
            // Ingest parses + LLM-enriches every node — a large doc can take
            // a while, so give it plenty of headroom.
            timeoutMs: 180_000,
        });
        return data as KnowledgeIngestResult;
    }

    async updateKnowledgeNode(
        campaignId: string,
        nodeId: string,
        payload: Partial<Pick<KnowledgeNode, "enabled" | "priority" | "summary" | "voice_answer" | "heading" | "content">>,
    ): Promise<{ id: string; updated: string[] }> {
        const data = await this.client().request({
            path: `/campaigns/${campaignId}/knowledge/nodes/${nodeId}`,
            method: "PATCH",
            body: payload,
            timeoutMs: 10_000,
        });
        return data as { id: string; updated: string[] };
    }

    /** Owner "test a question" — run the live retriever and return matches. */
    async testCampaignKnowledge(
        campaignId: string,
        query: string,
        k = 3,
    ): Promise<KnowledgeTestResponse> {
        const data = await this.client().request({
            path: `/campaigns/${campaignId}/knowledge/test`,
            method: "POST",
            body: { query, k },
            timeoutMs: 12_000,
        });
        return this.parseOrThrow(
            KnowledgeTestResponseSchema.refine((result) => result.query === query.trim()), data,
            { url: `/campaigns/${campaignId}/knowledge/test`, method: "POST" },
        );
    }

    async deleteKnowledgeSource(
        campaignId: string,
        sourceId: string,
    ): Promise<{ deleted: string; knowledge_mode: string }> {
        const data = await this.client().request({
            path: `/campaigns/${campaignId}/knowledge/sources/${sourceId}`,
            method: "DELETE",
            timeoutMs: 10_000,
        });
        return data as { deleted: string; knowledge_mode: string };
    }

    /* ---------- Passkeys (WebAuthn) ---------- */

    async checkUserHasPasskeys(email: string): Promise<boolean> {
        const path = "/auth/passkey-check";
        const method = "POST" as const;
        try {
            const data = await this.client().request({
                path,
                method,
                body: { email },
                timeoutMs: 5_000,
            });
            return z.object({ has_passkeys: z.boolean() }).parse(data).has_passkeys;
        } catch {
            return false;
        }
    }

    async beginPasskeyLogin(email?: string): Promise<{
        ceremony_id: string;
        options: Record<string, unknown>;
        has_passkeys: boolean;
    }> {
        const path = "/auth/passkeys/login/begin";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: email ? { email } : {},
            timeoutMs: 10_000,
        });
        return z.object({
            ceremony_id: z.string(),
            options: z.record(z.string(), z.unknown()),
            has_passkeys: z.boolean(),
        }).parse(data);
    }

    async completePasskeyLogin(
        ceremonyId: string,
        credentialResponse: Record<string, unknown>,
        options?: { signal?: AbortSignal; ownsOperation?: () => boolean }
    ): Promise<LoginResponse> {
        const path = "/auth/passkeys/login/complete";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            signal: options?.signal,
            ownsOperation: options?.ownsOperation,
            body: {
                ceremony_id: ceremonyId,
                credential_response: credentialResponse,
            },
            timeoutMs: 10_000,
        });
        return this.parseOrThrow(LoginResponseSchema, data, { url: `${apiBaseUrl()}${path}`, method });
    }

    async beginPasskeyRegistration(
        authenticatorType: "platform" | "cross-platform" | "any" = "any",
        displayName?: string
    ): Promise<{ ceremony_id: string; options: Record<string, unknown> }> {
        const path = "/auth/passkeys/register/begin";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: {
                authenticator_type: authenticatorType,
                display_name: displayName,
            },
            timeoutMs: 10_000,
        });
        return z.object({
            ceremony_id: z.string(),
            options: z.record(z.string(), z.unknown()),
        }).parse(data);
    }

    async completePasskeyRegistration(
        ceremonyId: string,
        credentialResponse: Record<string, unknown>,
        displayName?: string
    ): Promise<{ passkey_id: string; message: string }> {
        const path = "/auth/passkeys/register/complete";
        const method = "POST" as const;
        const data = await this.client().request({
            path,
            method,
            body: {
                ceremony_id: ceremonyId,
                credential_response: credentialResponse,
                display_name: displayName,
            },
            timeoutMs: 10_000,
        });
        return z.object({
            passkey_id: z.string(),
            message: z.string(),
        }).parse(data);
    }

    async listPasskeys(): Promise<Array<{
        id: string;
        credential_id: string;
        display_name: string;
        device_type: string;
        backed_up: boolean;
        transports: string[];
        created_at: string;
        last_used_at?: string | null;
    }>> {
        const path = "/auth/passkeys";
        const method = "GET" as const;
        const data = await this.client().request({ path, method, timeoutMs: 10_000 });
        return z.object({
            passkeys: z.array(z.object({
                id: z.string(),
                credential_id: z.string(),
                display_name: z.string(),
                device_type: z.string(),
                backed_up: z.boolean(),
                transports: z.array(z.string()),
                created_at: z.string(),
                // Backend returns null (not omitted) when the passkey has never been used.
                last_used_at: z.string().nullable().optional(),
            })),
        }).parse(data).passkeys;
    }

    async updatePasskey(passkeyId: string, displayName: string): Promise<void> {
        const path = `/auth/passkeys/${passkeyId}`;
        const method = "PATCH" as const;
        await this.client().request({
            path,
            method,
            body: { display_name: displayName },
            timeoutMs: 10_000,
        });
    }

    async deletePasskey(passkeyId: string): Promise<void> {
        const path = `/auth/passkeys/${passkeyId}`;
        const method = "DELETE" as const;
        await this.client().request({ path, method, timeoutMs: 10_000 });
    }
}

export const api = new ApiClient();
