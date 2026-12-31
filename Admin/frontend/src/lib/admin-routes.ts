/** Navigation mirrors existing backend require_admin / require_platform_admin gates. */
export const ADMIN_ROUTES = [
    { id: 'command-center', label: 'Command Center', path: '/', platformOnly: true },
    { id: 'tenants', label: 'Tenants', path: '/tenants', platformOnly: true },
    { id: 'partners', label: 'Partners', path: '/partners', platformOnly: true },
    { id: 'enquiries', label: 'Website Enquiries', path: '/enquiries', platformOnly: true },
    { id: 'users', label: 'Users & Roles', path: '/users', platformOnly: true },
    { id: 'calls', label: 'Calls', path: '/calls', platformOnly: true },
    { id: 'campaigns', label: 'Campaigns', path: '/campaigns', platformOnly: true },
    { id: 'trunks', label: 'Phone lines', path: '/trunks', platformOnly: true },
    { id: 'payments', label: 'Payments', path: '/payments', platformOnly: true },
    { id: 'inbound', label: 'Inbound Control', path: '/inbound', platformOnly: true },
    { id: 'actions', label: 'Actions', path: '/actions', platformOnly: false },
    { id: 'connectors', label: 'Connectors', path: '/connectors', platformOnly: true },
    { id: 'usage-cost', label: 'Usage & Cost', path: '/usage-cost', platformOnly: true },
    { id: 'plans', label: 'Plans', path: '/plans', platformOnly: true },
    { id: 'incidents', label: 'Incidents', path: '/incidents', platformOnly: true },
    { id: 'system-health', label: 'System Health', path: '/system-health', platformOnly: true },
    { id: 'do-not-call', label: 'Do not call', path: '/do-not-call', platformOnly: true },
    { id: 'safety', label: 'Safety', path: '/safety', platformOnly: true },
    { id: 'emergency-access', label: 'Emergency access', path: '/emergency-access', platformOnly: true },
    { id: 'stored-keys', label: 'Stored keys', path: '/stored-keys', platformOnly: true },
    { id: 'data-requests', label: 'Data requests', path: '/data-requests', platformOnly: true },
    { id: 'audit-log', label: 'Audit log', path: '/audit-log', platformOnly: true },
    { id: 'support', label: 'Support Tickets', path: '/support', platformOnly: true },
    { id: 'number-requests', label: 'Phone Number Requests', path: '/number-requests', platformOnly: true },
] as const;
export function normalizedAdminRole(role: string | undefined): string {
    if (role === 'super_admin') return 'platform_admin';
    if (role === 'admin' || role === 'owner') return 'tenant_admin';
    return role ?? '';
}
export function canAccessAdminRoute(path: string, role: string | undefined): boolean {
    // Support ticket and article views are nested under /support and share its rule;
    // a phone number request is nested under /number-requests the same way.
    const normalized = path === '/command-center' ? '/' : path.startsWith('/support/') ? '/support'
        : path.startsWith('/number-requests/') ? '/number-requests' : path;
    const rule = ADMIN_ROUTES.find((item) => item.path === normalized);
    const current = normalizedAdminRole(role);
    return Boolean(rule && (current === 'platform_admin' || (!rule.platformOnly && ['partner_admin', 'tenant_admin'].includes(current))));
}
export function adminLanding(role: string | undefined): string {
    return normalizedAdminRole(role) === 'platform_admin' ? '/' : '/actions';
}
export function safeAdminReturn(path: unknown, role: string | undefined): string {
    return typeof path === 'string' && canAccessAdminRoute(path, role) ? path : adminLanding(role);
}
