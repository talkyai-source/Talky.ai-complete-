/** Validate a scoped read before rendering any financial or license evidence. */
type Terms = {
    version: string; tier: number; partner_plan_name: string; minutes: number; users: number; agents: number;
    campaigns: number; concurrent_calls: number; allow_topups: boolean; bound_at: string;
};
type License = Pick<Terms, 'version' | 'tier' | 'partner_plan_name' | 'bound_at'> & {
    state: 'active' | 'deactivated'; purchased_at: string; paid_resumed_at: string | null;
};
type Usage = {
    used_minutes: number; included_minutes_left: number; purchased_minutes_left: number; remaining_minutes: number;
};
type Costs = {
    starts_at: string; ends_at: string; observed_events: number; priced_events: number; linked_calls: number;
    known_subtotal_usd: string | null; coverage: 'partial' | 'unavailable';
    assigned?: { lines: number; statements: number; calls: number; subtotal_usd: string } | null;
};
type Movement = { kind: 'topup' | 'refund' | 'adjustment' | 'dispute'; minutes: number; entries: number };
type History = {
    event_kind: string; version: string; result: 'applied' | 'stale' | 'unchanged'; actor_id: string | null;
    refund: boolean; recorded_at: string; occurred_at: string;
};
export type LicenseReview = {
    enabled: true; tenant_id: string; workspace: string; status: 'active' | 'paused' | 'none';
    license: License | null; current: Terms | null; usage: Usage | null; window_start: string | null; renews_at: string | null;
    movements: Movement[]; history: History[]; next_offset: number | null; costs: Costs | null;
};

export type LicenseMatch = {
    state: 'inactive' | 'active' | 'deactivated'; replaced: boolean; refunded: boolean; tier: number;
    partner_plan_name: string; purchased_at: string; tenant_id: string | null; workspace: string | null;
};

const record = (v: unknown): v is Record<string, unknown> => Boolean(v) && typeof v === 'object' && !Array.isArray(v);
const text = (v: unknown): v is string => typeof v === 'string' && v.trim().length > 0;
const count = (v: unknown): v is number => typeof v === 'number' && Number.isSafeInteger(v) && v >= 0;
const positive = (v: unknown): v is number => count(v) && v > 0;
const version = (v: unknown): v is string => text(v) && /^[a-z0-9][a-z0-9_-]{0,31}$/.test(v);
const uuid = (v: unknown): v is string => text(v) && /^[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}$/i.test(v);
const date = (v: unknown): v is string => text(v) && /^\d{4}-\d{2}-\d{2}T/.test(v) && Number.isFinite(Date.parse(v));

function costs(v: unknown): v is Costs {
    if (!record(v) || !date(v.starts_at) || !date(v.ends_at) || Date.parse(v.starts_at) >= Date.parse(v.ends_at)
        || !count(v.observed_events) || !count(v.priced_events) || !count(v.linked_calls)
        || v.priced_events > v.observed_events || v.linked_calls > v.observed_events) return false;
    const assigned = v.assigned;
    if (assigned !== undefined && assigned !== null && (
        !record(assigned) || !positive(assigned.lines) || !positive(assigned.statements) || !positive(assigned.calls)
        || assigned.statements > assigned.lines || assigned.calls > assigned.lines || !text(assigned.subtotal_usd)
        || !/^(?:0|[1-9]\d{0,31})(?:\.\d{1,9})?$/.test(assigned.subtotal_usd)
        || !/[1-9]/.test(assigned.subtotal_usd)
    )) return false;
    if (v.known_subtotal_usd === null) return v.coverage === 'unavailable' && v.priced_events === 0;
    return v.coverage === 'partial' && v.priced_events > 0 && text(v.known_subtotal_usd)
        && /^-?\d{1,32}(?:\.\d{1,6})?$/.test(v.known_subtotal_usd);
}

function event(v: unknown): v is History {
    return record(v) && text(v.event_kind)
        && ['purchase', 'activate', 'upgrade', 'downgrade', 'migrate', 'deactivate', 'bind', 'resume'].includes(v.event_kind)
        && version(v.version) && text(v.result) && ['applied', 'stale', 'unchanged'].includes(v.result)
        && (v.actor_id === null || uuid(v.actor_id))
        && typeof v.refund === 'boolean' && (!v.refund || v.event_kind === 'deactivate')
        && date(v.recorded_at) && date(v.occurred_at);
}

function movement(v: unknown): v is Movement {
    return record(v) && text(v.kind) && ['topup', 'refund', 'dispute', 'adjustment'].includes(v.kind)
        && positive(v.entries) && Number.isSafeInteger(v.minutes);
}

function plan(v: unknown): v is Terms {
    return record(v) && version(v.version) && text(v.partner_plan_name) && date(v.bound_at)
        && [v.tier, v.minutes, v.agents, v.users, v.campaigns, v.concurrent_calls].every(positive)
        && typeof v.allow_topups === 'boolean';
}

function license(v: unknown): v is License {
    return record(v) && version(v.version) && text(v.partner_plan_name) && positive(v.tier)
        && (v.state === 'active' || v.state === 'deactivated') && date(v.bound_at) && date(v.purchased_at)
        && (v.paid_resumed_at === null || (v.state === 'deactivated' && date(v.paid_resumed_at)));
}

function usage(v: unknown): v is Usage {
    return record(v) && count(v.used_minutes) && count(v.included_minutes_left) && count(v.remaining_minutes)
        && count(v.purchased_minutes_left) && v.remaining_minutes === v.included_minutes_left + v.purchased_minutes_left;
}

export function isLicenseReview(v: unknown, tenantId: string, offset: number): v is LicenseReview {
    if (!record(v) || v.enabled !== true || !uuid(tenantId) || v.tenant_id !== tenantId || !text(v.workspace)
        || !count(offset) || offset > 10000 || !Array.isArray(v.history) || v.history.length > 25 || !v.history.every(event)
        || !Array.isArray(v.movements) || v.movements.length > 4 || !v.movements.every(movement)
        || (v.next_offset !== null && (v.history.length !== 25 || v.next_offset !== offset + 25 || v.next_offset > 10000))) return false;
    if (v.license === null) return v.current === null && v.status === 'none' && v.usage === null && v.costs === null
        && v.window_start === null && v.renews_at === null && v.history.length === 0 && v.movements.length === 0;
    if (!license(v.license) || !costs(v.costs)) return false;
    if (v.status === 'active') {
        return v.license.state === 'active' && plan(v.current) && v.current.version === v.license.version
            && v.current.tier === v.license.tier && usage(v.usage) && v.usage.included_minutes_left <= v.current.minutes
            && date(v.window_start) && date(v.renews_at) && Date.parse(v.window_start) < Date.parse(v.renews_at);
    }
    return v.license.state === 'deactivated' && v.current === null && v.window_start === null && v.renews_at === null
        && ((v.status === 'none' && v.usage === null)
            || (v.status === 'paused' && usage(v.usage) && v.usage.included_minutes_left === 0));
}

export function isLicenseSearch(v: unknown): v is { enabled: true; match: LicenseMatch | null } {
    if (!record(v) || v.enabled !== true) return false;
    const match = v.match;
    if (match === null) return true;
    return record(match) && text(match.state) && ['inactive', 'active', 'deactivated'].includes(match.state)
        && typeof match.replaced === 'boolean' && typeof match.refunded === 'boolean'
        && (!match.refunded || match.state === 'deactivated')
        && positive(match.tier) && text(match.partner_plan_name) && date(match.purchased_at)
        && ((match.tenant_id === null && match.workspace === null)
            || (uuid(match.tenant_id) && text(match.workspace) && match.state !== 'inactive'));
}

export function observedCost(cost: Costs): string {
    if (cost.known_subtotal_usd === null) return 'Unavailable';
    return cost.known_subtotal_usd + ' USD';
}
