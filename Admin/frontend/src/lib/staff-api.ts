/** Staff actions on one customer (backend admin/staff_controls.py). */
import { api, type TenantMutationReceipt } from './api';

export interface StaffPlan {
    id: string;
    name: string;
    price: number;
    billing_period: string | null;
    minutes: number;
    agents: number | null;
    concurrent_calls: number | null;
    billing_model: string | null;
}

export interface CustomerLineRequest {
    trunk_name: string;
    sip_domain: string;
    port: number;
    transport: 'udp' | 'tcp' | 'tls';
    direction: 'both' | 'inbound' | 'outbound';
    auth_username?: string;
    auth_password?: string;
    metadata?: { register: boolean };
}

/** The parts of SIPTrunkResponse the panel reads. */
export interface CustomerLine {
    id: string;
    is_active: boolean;
}

const part = encodeURIComponent;

export const getStaffPlans = () => api.send<{ items: StaffPlan[] }>('/admin/plans');

export const changeTenantPlan = (tenantId: string, body: { plan_id: string; reason: string; expected_updated_at: string | null }) =>
    api.send<TenantMutationReceipt>(`/admin/tenants/${part(tenantId)}/plan`, { method: 'POST', body });

/** The customer handler's answer: how the live calls ended (backend campaigns.py). */
export interface CampaignEnded {
    termination_summary?: { status?: string; deferred?: number; unconfirmed?: number } | null;
}

/** What happened to the live calls, in the customer page's words. */
export function liveCallsText(answer: CampaignEnded): string {
    const summary = answer.termination_summary;
    if (summary?.status === 'confirmed') return 'All live calls were ended.';
    if (summary?.status === 'partial') {
        const left = Number(summary.deferred ?? summary.unconfirmed ?? 0) || 0;
        return left === 1 ? '1 live call is still ending.' : `${left} live calls are still ending.`;
    }
    return 'Live calls could not be checked. Some may still be ending.';
}

export const stopOrPauseCampaign = (campaignId: string, action: 'pause' | 'stop', reason: string) =>
    api.send<CampaignEnded>(`/admin/campaigns/${part(campaignId)}/${action}`, { method: 'POST', body: { reason } });

export const addCustomerLine = (tenantId: string, body: CustomerLineRequest, idempotencyKey: string) =>
    api.send<CustomerLine>(`/admin/tenants/${part(tenantId)}/sip-trunks`,
        { method: 'POST', body, headers: { 'Idempotency-Key': idempotencyKey } });

export const switchCustomerLine = (trunkId: string, on: boolean, reason: string, idempotencyKey: string) =>
    api.send<CustomerLine>(`/admin/sip-trunks/${part(trunkId)}/${on ? 'activate' : 'deactivate'}`,
        { method: 'POST', body: { reason }, headers: { 'Idempotency-Key': idempotencyKey } });

type StaffError = { code: string; message: string; status?: number; details?: unknown };

/** The server's own words, with the field messages of a refused form (never the typed values). */
export function serverMessage(error: StaffError): string {
    const fields = Array.isArray(error.details)
        ? error.details.map((entry: { msg?: unknown }) => typeof entry?.msg === 'string' ? entry.msg.replace(/^Value error, /, '') : '').filter(Boolean)
        : [];
    return fields.length ? `${error.message}: ${fields.join('; ')}` : error.message;
}

/** True when we cannot know whether the server did the work. */
function unanswered(error: StaffError) {
    return !error.status || error.status >= 500 || error.code === 'INVALID_RESPONSE' || /still processing/i.test(error.message);
}

/** One Idempotency-Key per attempt. It is kept only while that attempt has had no clear answer. */
export function createAttemptKeys() {
    const held = new Map<string, string>();
    return {
        keyFor(attempt: string) {
            const key = held.get(attempt) ?? crypto.randomUUID();
            held.set(attempt, key);
            return key;
        },
        answered(attempt: string, error?: StaffError) {
            if (!error || !unanswered(error)) held.delete(attempt);
        },
        forget(attempt: string) { held.delete(attempt); },
    };
}

export type AttemptKeys = ReturnType<typeof createAttemptKeys>;

export const archiveTenant = (tenantId: string, body: { expected_updated_at: string | null; reason: string }) =>
    api.send<TenantMutationReceipt>(`/admin/tenants/${part(tenantId)}/archive`, { method: 'POST', body });

/** The fields of TenantCallLimitsSchema (backend call_limits.py). A save replaces all of them. */
export const CALL_LIMIT_FIELDS = [
    'calls_per_minute', 'calls_per_hour', 'calls_per_day', 'max_concurrent_calls', 'max_queue_size',
    'monthly_minutes_allocated', 'monthly_minutes_used', 'monthly_spend_cap', 'monthly_spend_used',
    'max_call_duration_seconds', 'min_call_interval_seconds', 'allowed_country_codes', 'blocked_country_codes',
    'blocked_prefixes', 'features_enabled', 'features_disabled', 'respect_business_hours',
    'business_hours_start', 'business_hours_end', 'business_hours_timezone', 'is_active',
] as const;

/** The parts the panel reads. Money may arrive as text. */
export interface CallLimits {
    tenant_id: string;
    is_default?: boolean;
    calls_per_minute: number;
    calls_per_hour: number;
    calls_per_day: number;
    max_concurrent_calls: number;
    max_call_duration_seconds: number;
    monthly_spend_cap: number | string | null;
    allowed_country_codes: string[] | null;
    blocked_country_codes: string[] | null;
    blocked_prefixes: string[] | null;
    respect_business_hours: boolean;
    business_hours_start: string | null;
    business_hours_end: string | null;
    business_hours_timezone: string | null;
}

export type CallLimitsBody = Partial<Record<(typeof CALL_LIMIT_FIELDS)[number], unknown>>;

export const getCallLimits = (tenantId: string) => api.send<CallLimits>(`/admin/tenants/${part(tenantId)}/call-limits`);

export const saveCallLimits = (tenantId: string, body: CallLimitsBody) =>
    api.send<CallLimits>(`/admin/tenants/${part(tenantId)}/call-limits`, { method: 'PUT', body });

export const putStandardCallLimits = (tenantId: string, reason: string) =>
    api.send<{ changed: boolean }>(`/admin/tenants/${part(tenantId)}/call-limits/standard`, { method: 'POST', body: { reason } });

/** An incoming call whose minutes wait for a decision (backend admin/staff_upkeep.py). */
export interface HeldCall {
    call_id: string;
    tenant_id: string;
    tenant_name: string | null;
    created_at: string;
    duration_seconds: number | null;
    hold_reason: string | null;
}

export const HELD_LIMIT = 100;
export const listHeldCalls = () => api.send<{ items: HeldCall[] }>(`/admin/billing-holds?limit=${HELD_LIMIT}`);

export interface ReleaseHoldBody {
    hold_reason: string;
    decision: 'release_unanswered';
    evidence_type: 'carrier_cdr' | 'provider_usage_record';
    evidence_reference: string;
    evidence_sha256: string;
    adjudication_reason: string;
}

export const releaseHeldCall = (tenantId: string, callId: string, body: ReleaseHoldBody, idempotencyKey: string) =>
    api.send<{ call_id: string; billing_status: string }>(
        `/admin/inbound/tenants/${part(tenantId)}/calls/${part(callId)}/billing-hold/resolve`,
        { method: 'POST', body, headers: { 'Idempotency-Key': idempotencyKey } });
