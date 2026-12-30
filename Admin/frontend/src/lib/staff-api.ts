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
