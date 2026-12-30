/** Partners and their call limits (backend admin/partners.py and call_limits.py). */
import { api } from './api';

export interface Partner {
    id: string;
    /** The partner's own workspace: its limits are kept under this id. */
    account_id: string;
    name: string;
    status: 'active' | 'suspended' | 'pending_deletion' | 'unknown';
    tenant_count: number;
}

export const PARTNER_PAGE = 20;

export const listPartners = (q: string, page: number) => {
    const search = new URLSearchParams();
    if (q) search.set('q', q);
    search.set('page', String(page));
    search.set('page_size', String(PARTNER_PAGE));
    return api.send<{ items: Partner[]; total: number }>(`/admin/partners?${search}`);
};

/** The fields of PartnerLimitsSchema. A save replaces all of them. */
export const PARTNER_LIMIT_FIELDS = [
    'max_tenants', 'aggregate_calls_per_minute', 'aggregate_calls_per_hour', 'aggregate_calls_per_day',
    'aggregate_concurrent_calls', 'revenue_share_percent', 'min_billing_amount', 'max_billing_amount',
    'feature_whitelist', 'feature_blacklist', 'fraud_detection_sensitivity', 'is_active',
] as const;

/** The parts the panel reads. */
export interface PartnerLimits {
    partner_id: string;
    is_default?: boolean;
    aggregate_concurrent_calls: number;
    aggregate_calls_per_minute: number;
    aggregate_calls_per_hour: number;
    aggregate_calls_per_day: number;
}

export type PartnerLimitsBody = Partial<Record<(typeof PARTNER_LIMIT_FIELDS)[number], unknown>>;

const limitsPath = (accountId: string) => `/admin/partners/${encodeURIComponent(accountId)}/limits`;

export const getPartnerLimits = (accountId: string) => api.send<PartnerLimits>(limitsPath(accountId));

export const savePartnerLimits = (accountId: string, body: PartnerLimitsBody) =>
    api.send<PartnerLimits>(limitsPath(accountId), { method: 'PUT', body });
