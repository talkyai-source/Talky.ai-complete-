// Typed calls for the staff pages: do not call, safety, emergency access, stored keys,
// data requests, audit log and minute bundles. Shapes mirror the server models.
import { api, type BillingPackage } from './api';

const READ = { timeoutMs: 20_000 };
const seg = encodeURIComponent;

/** Query string from the set values only; false and 0 are values, '' is not. */
export function query(params: Record<string, string | number | boolean | undefined>): string {
    const search = new URLSearchParams();
    for (const [key, value] of Object.entries(params)) if (value !== undefined && value !== '') search.set(key, String(value));
    const text = search.toString();
    return text ? `?${text}` : '';
}
const get = <T>(path: string) => api.send<T>(path, READ);
const write = <T>(method: 'POST' | 'PUT' | 'PATCH' | 'DELETE', path: string, body?: unknown) =>
    api.send<T>(path, { method, body, timeoutMs: 30_000 });

// ---- Do not call: /admin/dnc (call_limits.py) --------------------------------

export interface DncEntry {
    id: string; phone_number: string; normalized_number: string; source: string;
    reason: string | null; expires_at: string | null; created_at: string;
}
export const DNC_LIMIT = 200;
export const listDnc = (filters: { tenant_id?: string; phone_number?: string }) =>
    get<DncEntry[]>(`/admin/dnc${query({ ...filters, limit: DNC_LIMIT })}`);
export const addDnc = (tenantId: string, body: { phone_number: string; source: string; reason?: string; expires_at?: string }) =>
    write<DncEntry>('POST', `/admin/dnc${query({ tenant_id: tenantId })}`, body);
export const removeDnc = (id: string) => write<unknown>('DELETE', `/admin/dnc/${seg(id)}`);

// ---- Abuse alerts and rules: /admin/abuse ------------------------------------

export interface AbuseEvent {
    id: string; tenant_id: string; tenant_name: string | null; partner_id: string | null;
    event_type: string; severity: string; trigger_value: number | null; threshold_value: number | null;
    phone_number_called: string | null; call_id: string | null; destination_country: string | null;
    action_taken: string; action_details: Record<string, unknown> | null; resolved_at: string | null;
    resolved_by: string | null; resolution_notes: string | null; false_positive: boolean | null; created_at: string;
}
export interface AbuseRuleInput {
    rule_name: string; rule_type: string; parameters: Record<string, unknown>;
    warn_threshold: number | null; block_threshold: number | null; action_on_trigger: string;
    analysis_window_minutes: number; priority: number; is_active: boolean;
}
export interface AbuseRule extends AbuseRuleInput { id: string; tenant_id: string | null; created_at: string; updated_at: string }
/** What the server checks calls against (backend abuse_rules.py). */
export const RULE_TYPES = ['velocity_spike', 'repeat_number', 'sequential_dialing', 'toll_fraud', 'international_spike',
    'short_duration_pattern', 'wangiri'];
export const RULE_ACTIONS = ['flag', 'warn', 'throttle', 'block'];
export const listAbuseEvents = (filters: { hours: number; severity?: string; unresolved_only?: boolean; tenant_id?: string }) =>
    get<AbuseEvent[]>(`/admin/abuse/events${query({ ...filters, limit: 200 })}`);
export const getAbuseEvent = (id: string) => get<AbuseEvent>(`/admin/abuse/events/${seg(id)}`);
export const resolveAbuseEvent = (id: string, body: { notes: string; false_positive: boolean }) =>
    write<AbuseEvent>('POST', `/admin/abuse/events/${seg(id)}/resolve`, body);
export const listAbuseRules = (tenantId: string) => get<AbuseRule[]>(`/admin/abuse/rules${query({ tenant_id: tenantId })}`);
export const createAbuseRule = (tenantId: string, body: AbuseRuleInput) =>
    write<AbuseRule>('POST', `/admin/abuse/rules${query({ tenant_id: tenantId })}`, body);
export const updateAbuseRule = (id: string, body: AbuseRuleInput) => write<AbuseRule>('PUT', `/admin/abuse/rules/${seg(id)}`, body);
export const deleteAbuseRule = (id: string) => write<unknown>('DELETE', `/admin/abuse/rules/${seg(id)}`);

// ---- Security events: /admin/security-events ---------------------------------

export interface SecurityEvent {
    event_id: string; created_at: string; event_type: string; severity: string; status: string;
    tenant_id: string | null; user_id: string | null; title: string; description: string | null;
    detection_source: string; evidence: Record<string, unknown> | null; assigned_to: string | null;
    resolved_at: string | null; resolved_by: string | null; resolution_notes: string | null;
    auto_action_taken: string | null; sla_deadline: string | null;
}
export const SECURITY_PAGE = 50;
export const listSecurityEvents = (filters: { status?: string; severity?: string; tenant_id?: string; user_query?: string; offset: number }) =>
    get<SecurityEvent[]>(`/admin/security-events/events${query({ ...filters, limit: SECURITY_PAGE })}`);
export const getSecurityEvent = (id: string) => get<SecurityEvent>(`/admin/security-events/events/${seg(id)}`);
export const openSecurityAlerts = () => get<{ critical_count: number; high_count: number; overdue_count: number }>('/admin/security-events/alerts/open');
export const overdueSecurityAlerts = () => get<{ overdue_count: number }>('/admin/security-events/alerts/overdue');
export const resolveSecurityEvent = (id: string, notes: string) =>
    write<SecurityEvent>('POST', `/admin/security-events/events/${seg(id)}/resolve${query({ resolution_notes: notes })}`);
export const escalateSecurityEvent = (id: string, reason: string) =>
    write<unknown>('POST', `/admin/security-events/events/${seg(id)}/escalate${query({ reason })}`);

export interface CloseEventsFilter { reason: string; before: string; event_type?: string; severity?: string }
export const closeSecurityEvents = (body: CloseEventsFilter) =>
    write<{ closed: number; remaining: number }>('POST', '/admin/security-events/events/close-many', body);

// ---- Emergency access: /admin/emergency --------------------------------------

export interface EmergencySummary {
    request_id: string; requestor_id: string; scenario: string; justification: string; requested_access: string[];
    status: string; created_at: string; approvals: number; approvers_required: number;
    /** What an approved session can do; null means the request is only a written record. */
    opens?: string | null; subject_name?: string | null; subject_email?: string | null;
}
export interface EmergencyDetail {
    request_id: string; requestor_id: string; scenario: string; justification: string; requested_access: string[];
    status: string; approvals: { approver_id: string; approved_at: string; method: string }[];
    approvers_required: number; created_at: string; approved_at: string | null; expires_at: string;
    session_created_at: string | null; session_terminated_at: string | null; actions_taken: unknown[]; reviewed_at: string | null; review_notes: string | null;
    opens?: string | null; subject_name?: string | null; subject_email?: string | null;
}
export interface EmergencyCreated { request_id: string; status: string; approvals_required: number; expires_at: string }
export interface EmergencySession { session_token: string; expires_at: string; permissions: string[]; warning: string }
export interface EmergencyApproval { fully_approved: boolean; approvals_received: number; approvals_required: number }
export const listEmergency = (status: string) => get<{ requests: EmergencySummary[] }>(`/admin/emergency/requests${query({ status })}`);
export const getEmergency = (id: string) => get<EmergencyDetail>(`/admin/emergency/${seg(id)}`);
export const requestEmergency = (body: { scenario: string; justification: string; requested_access: string[]; subject_user_id?: string }) =>
    write<EmergencyCreated>('POST', '/admin/emergency/request', body);
export const approveEmergency = (id: string, code: string) =>
    write<EmergencyApproval>('POST', `/admin/emergency/${seg(id)}/approve`, { method: 'totp', verification_code: code });
export const denyEmergency = (id: string, reason: string) => write<unknown>('POST', `/admin/emergency/${seg(id)}/deny`, { reason });
export const startEmergencySession = (id: string) => write<EmergencySession>('POST', `/admin/emergency/${seg(id)}/session`);
export const resetSecondStep = (id: string, token: string) =>
    write<{ reset: boolean; next_step: string }>('POST', `/admin/emergency/${seg(id)}/reset-second-step`, { session_token: token });
export const endEmergencySession = (id: string, reason: string) =>
    write<unknown>('DELETE', `/admin/emergency/${seg(id)}/session${query({ reason })}`);
export const reviewEmergency = (id: string, notes: string) => write<unknown>('POST', `/admin/emergency/${seg(id)}/review`, { notes });

// ---- Stored keys: /admin/secrets ----------------------------------------------

export interface StoredKey {
    secret_id: string; tenant_id: string | null; secret_type: string; secret_name: string; description: string | null;
    version: number; created_at: string; updated_at: string; expires_at: string | null; last_accessed_at: string | null;
    access_count: number; status: string; rotated_from: string | null; rotated_to: string | null;
}
export interface NewKey {
    secret_name: string; secret_type: string; description?: string; value: Record<string, string>;
    rotation_days: number; test_key: boolean;
}
/** An empty tenantId means the platform's own keys. */
const keyBase = (tenantId: string) => tenantId ? `/admin/secrets/tenants/${seg(tenantId)}/secrets` : '/admin/secrets/platform/secrets';
export const listKeys = (tenantId: string, includeInactive: boolean) =>
    get<{ secrets: StoredKey[] }>(`${keyBase(tenantId)}${tenantId ? query({ include_inactive: includeInactive }) : ''}`);
export const expiringKeys = (days: number) => get<{ secrets: StoredKey[]; count: number }>(`/admin/secrets/expiring${query({ days })}`);
export const createKey = (tenantId: string, body: NewKey) =>
    write<{ secret_id: string; api_key?: string | null }>('POST', keyBase(tenantId), body);
export const replaceKey = (tenantId: string, id: string, body: { grace_period_hours: number; value?: Record<string, string> }) =>
    write<{ rotated: boolean; api_key?: string }>('POST', `${keyBase(tenantId)}/${seg(id)}/rotate`, body);
export const revokeKey = (tenantId: string, id: string, reason: string) =>
    write<unknown>('DELETE', `${keyBase(tenantId)}/${seg(id)}${query({ reason })}`);
export const compromiseKey = (tenantId: string, id: string, reason: string) =>
    write<unknown>('POST', `${keyBase(tenantId)}/${seg(id)}/compromise${query({ reason })}`);

// ---- Data requests: /admin/dsar -----------------------------------------------

export type DsarScope = { tenant_id: string } & ({ phone: string } | { email: string } | { whole_tenant: true });
export interface DsarManifest {
    subject_kind: string; counts: Record<string, number>; complete: boolean; legal_hold: boolean | null;
    issues: { code: string; table?: string }[]; missing_tables: string[]; coverage: string;
    retained_or_unimplemented_scopes: { scope: string; reason: string }[];
}
export const previewDsar = (scope: DsarScope) => write<DsarManifest>('POST', '/admin/dsar/preview', scope);
export const exportDsar = (scope: DsarScope) => api.postForFile('/admin/dsar/export', scope);

// ---- Audit log: /admin/audit ---------------------------------------------------

export interface AuditEntry {
    event_id: string; event_time: string; event_type: string; event_category: string; severity: string;
    actor_id: string | null; actor_type: string; actor_name: string | null; tenant_id: string | null;
    resource_type: string | null; resource_id: string | null; action: string; description: string | null;
    ip_address: string | null; user_agent: string | null; session_id: string | null;
    before_state: Record<string, unknown> | null; after_state: Record<string, unknown> | null;
    metadata: Record<string, unknown> | null; compliance_tags: string[];
}
export const AUDIT_PAGE = 50;
export interface AuditFilters {
    start_date?: string; end_date?: string; tenant_id?: string; severity?: string; event_type?: string;
    event_group?: string; user_query?: string; offset: number;
}
export const listAudit = (filters: AuditFilters) => get<AuditEntry[]>(`/admin/audit/logs${query({ ...filters, limit: AUDIT_PAGE })}`);
export const getAuditEntry = (id: string) => get<AuditEntry>(`/admin/audit/logs/${seg(id)}`);
export const exportAudit = (params: { start_date: string; end_date: string; tenant_id?: string }) =>
    api.postForFile(`/admin/audit/logs/export${query({ ...params, format: 'csv' })}`);
export const auditFailedLogins = (days: number) => get<{ period_days: number; total_failed: number; unique_ips: number; blocked_attempts: number }>(
    `/admin/audit/stats/failed-logins${query({ days })}`);
export const auditEventCounts = (days: number) => get<{ period_days: number; events_by_type: Record<string, number> }>(
    `/admin/audit/stats/events-by-type${query({ days })}`);
export const verifyAudit = () => api.send<{ valid: boolean; entries_checked: number; errors: { event_id: string; error: string }[] }>(
    '/admin/audit/verify-integrity', { timeoutMs: 120_000 });

// ---- Minute bundles: /admin/billing/packages ------------------------------------

export type BundleChange = Partial<Pick<BillingPackage, 'name' | 'minutes' | 'price_cents' | 'is_active' | 'sort_order'>>;
export const createBundle = (body: BillingPackage) => write<BillingPackage>('POST', '/admin/billing/packages', body);
export const updateBundle = (code: string, body: BundleChange) => write<BillingPackage>('PATCH', `/admin/billing/packages/${seg(code)}`, body);
