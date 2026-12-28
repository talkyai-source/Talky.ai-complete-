"use client";

import { createContext, useContext, useEffect, useMemo, useState } from "react";
import { AlertTriangle, Loader2, ShieldAlert } from "lucide-react";
import { type MeResponse } from "@/lib/api";
import { useAuth } from "@/hooks/useAuth";
import { SUBSCRIPTION_SUSPENDED_TEXT, isSubscriptionSuspended } from "@/lib/account-state";
import { cn } from "@/lib/utils";

// 30-second freshness for suspension state. After Phase 3 the parallel
// /auth/me query was removed in favour of AuthContext.refreshUser() so
// only ONE /auth/me fires on dashboard mount instead of two racing each
// other through the post-login cookie-commit window.
const SUSPENSION_POLL_INTERVAL_MS = 30_000;

type SuspensionScope = "partner" | "tenant" | null;

type SuspensionState = {
    partnerId: string | null;
    tenantId: string | null;
    partnerStatus: "active" | "suspended";
    tenantStatus: "active" | "suspended";
    suspended: boolean;
    /** Admin "Suspend" (account_state suspended_subscription): a banner only, nothing is made inert. */
    subscriptionSuspended: boolean;
    scope: SuspensionScope;
    reason: string | null;
    suspendedAt: string | null;
};

type ScopedSuspensionOverride = {
    targetType: "partner" | "tenant";
    targetId: string;
    status: "active" | "suspended";
    reason?: string | null;
};

type SuspensionContextValue = {
    state: SuspensionState;
    loading: boolean;
    refresh: () => Promise<void>;
    applyScopedUpdate: (input: ScopedSuspensionOverride) => void;
};

const defaultState: SuspensionState = {
    partnerId: null,
    tenantId: null,
    partnerStatus: "active",
    tenantStatus: "active",
    suspended: false,
    subscriptionSuspended: false,
    scope: null,
    reason: null,
    suspendedAt: null,
};

const SuspensionStateContext = createContext<SuspensionContextValue | undefined>(undefined);

function deriveSuspensionState(me: Partial<MeResponse> | null | undefined): SuspensionState {
    if (!me) return defaultState;
    const partnerStatus = me.partner_status === "suspended" ? "suspended" : "active";
    const tenantStatus = me.tenant_status === "suspended" ? "suspended" : "active";
    // The schema-level `suspended_scope` is a free-form string from the
    // backend — narrow it to the runtime SuspensionScope union here.
    const fallbackScope: SuspensionScope =
        me.suspended_scope === "tenant" || me.suspended_scope === "partner"
            ? me.suspended_scope
            : null;
    const scope: SuspensionScope =
        tenantStatus === "suspended"
            ? "tenant"
            : partnerStatus === "suspended"
              ? "partner"
              : fallbackScope;

    return {
        partnerId: me.partner_id?.trim() ? me.partner_id : null,
        tenantId: me.tenant_id?.trim() ? me.tenant_id : null,
        partnerStatus,
        tenantStatus,
        suspended: partnerStatus === "suspended" || tenantStatus === "suspended",
        subscriptionSuspended: isSubscriptionSuspended(me),
        scope,
        reason: me.suspension_reason?.trim() ? me.suspension_reason : null,
        suspendedAt: me.suspended_at?.trim() ? me.suspended_at : null,
    };
}

function mergeSuspensionState(serverState: SuspensionState, override: ScopedSuspensionOverride | null): SuspensionState {
    if (!override) return serverState;

    if (override.targetType === "partner" && serverState.partnerId === override.targetId) {
        const partnerStatus = override.status;
        const tenantStatus = serverState.tenantStatus;
        return {
            ...serverState,
            partnerStatus,
            suspended: partnerStatus === "suspended" || tenantStatus === "suspended",
            scope: tenantStatus === "suspended" ? "tenant" : partnerStatus === "suspended" ? "partner" : null,
            reason: override.reason ?? serverState.reason,
        };
    }

    if (override.targetType === "tenant" && serverState.tenantId === override.targetId) {
        const tenantStatus = override.status;
        const partnerStatus = serverState.partnerStatus;
        return {
            ...serverState,
            tenantStatus,
            suspended: partnerStatus === "suspended" || tenantStatus === "suspended",
            scope: tenantStatus === "suspended" ? "tenant" : partnerStatus === "suspended" ? "partner" : null,
            reason: override.reason ?? serverState.reason,
        };
    }

    return serverState;
}

export function SuspensionStateProvider({ children }: { children: React.ReactNode }) {
    // Phase 3 of universal-auth-state: consume user from AuthContext rather
    // than firing our own parallel /auth/me. The 30s freshness loop calls
    // AuthContext.refreshUser({ silent: true }) so transient blips can't
    // tear down auth state and bounce the user to /login.
    const { user, loading: authLoading, refreshUser } = useAuth();
    const [override, setOverride] = useState<ScopedSuspensionOverride | null>(null);

    const serverState = useMemo(() => deriveSuspensionState(user), [user]);
    const state = useMemo(() => mergeSuspensionState(serverState, override), [override, serverState]);

    useEffect(() => {
        if (!user) {
            // Clears any optimistic override left over from a previous
            // session once the user logs out / auth clears — override must
            // not survive across accounts.
            // eslint-disable-next-line react-hooks/set-state-in-effect -- clears the stale optimistic override when the authenticated user goes away
            setOverride(null);
        }
    }, [user]);

    useEffect(() => {
        if (!override) return;
        if (mergeSuspensionState(serverState, override).suspended === serverState.suspended) {
            if (override.targetType === "partner" && serverState.partnerId === override.targetId && serverState.partnerStatus === override.status) {
                // Server state (arrived via the poll/visibility refresh)
                // now agrees with the optimistic override, so the override
                // is no longer needed — this reconciles against data that
                // only shows up asynchronously, not something derivable at
                // render time.
                // eslint-disable-next-line react-hooks/set-state-in-effect -- drops the optimistic override once server-refreshed state confirms it
                setOverride(null);
                return;
            }
            if (override.targetType === "tenant" && serverState.tenantId === override.targetId && serverState.tenantStatus === override.status) {
                setOverride(null);
            }
        }
    }, [override, serverState]);

    // 30-second freshness loop. Only polls when there's an active user
    // and the document is visible — no point burning CPU + bandwidth on
    // /auth/me for a backgrounded tab. Tab returning to focus triggers
    // a refresh via the visibilitychange listener below so suspension
    // state is up-to-date the moment the user looks at the page again.
    useEffect(() => {
        if (!user) return;
        let cancelled = false;
        const tick = () => {
            if (cancelled) return;
            if (typeof document !== "undefined" && document.visibilityState === "hidden") return;
            // silent: true — a transient /auth/me failure in the freshness
            // loop must NOT bounce the user back to /login. The previous
            // implementation tore down auth state on any error, which
            // turned a 200ms network blip every 30 seconds into a logout.
            void refreshUser({ silent: true });
        };
        const handle = setInterval(tick, SUSPENSION_POLL_INTERVAL_MS);
        return () => {
            cancelled = true;
            clearInterval(handle);
        };
    }, [user, refreshUser]);

    // Refresh when the tab becomes visible again — covers the "left it
    // open in a background tab for an hour" case where the interval
    // didn't fire.
    useEffect(() => {
        if (typeof document === "undefined") return;
        if (!user) return;
        const onVisibility = () => {
            if (document.visibilityState === "visible") void refreshUser({ silent: true });
        };
        document.addEventListener("visibilitychange", onVisibility);
        return () => document.removeEventListener("visibilitychange", onVisibility);
    }, [user, refreshUser]);

    // Cross-tab suspension push: when an admin in another tab applies a
    // suspension change via applyScopedUpdate(), receivers refetch their
    // user state immediately rather than waiting for the next 30s tick.
    useEffect(() => {
        if (typeof BroadcastChannel === "undefined") return;
        const channel = new BroadcastChannel("account-suspension");
        channel.onmessage = () => {
            void refreshUser({ silent: true });
        };
        return () => channel.close();
    }, [refreshUser]);

    const value = useMemo<SuspensionContextValue>(
        () => ({
            state,
            // loading is true only during AuthContext's bootstrap — once
            // that resolves there's no separate suspension load to wait on.
            loading: Boolean(user) && authLoading,
            refresh: async () => {
                await refreshUser();
            },
            applyScopedUpdate: (input) => {
                setOverride(input);
                try {
                    const channel = typeof BroadcastChannel !== "undefined" ? new BroadcastChannel("account-suspension") : null;
                    channel?.postMessage(input);
                    channel?.close();
                } catch {
                }
            },
        }),
        [state, user, authLoading, refreshUser]
    );

    return <SuspensionStateContext.Provider value={value}>{children}</SuspensionStateContext.Provider>;
}

export function useSuspensionState() {
    const context = useContext(SuspensionStateContext);
    if (!context) {
        throw new Error("useSuspensionState must be used within a SuspensionStateProvider");
    }
    return context;
}

export function SuspensionBanner({ className }: { className?: string }) {
    const { state, loading } = useSuspensionState();

    // A hold outranks a suspended subscription, as on the server.
    const subscriptionOnly = state.subscriptionSuspended && !state.suspended;
    const flagged = state.suspended || subscriptionOnly;

    if (!flagged && !loading) return null;

    return (
        <div
            className={cn(
                "rounded-2xl border px-4 py-3 shadow-sm",
                flagged ? "border-red-500/30 bg-red-500/10 text-red-50" : "border-amber-500/30 bg-amber-500/10 text-foreground",
                className
            )}
            role="status"
            aria-live="polite"
            data-testid="account-status-banner"
        >
            <div className="flex items-start gap-3">
                <div
                    className={cn(
                        "mt-0.5 flex h-9 w-9 items-center justify-center rounded-full border shrink-0",
                        flagged ? "border-red-500/30 bg-red-500/20 text-red-700 dark:text-red-100" : "border-amber-500/30 bg-amber-500/20 text-amber-800 dark:text-amber-100"
                    )}
                >
                    {loading && !flagged ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : flagged ? <ShieldAlert className="h-4 w-4" aria-hidden /> : <AlertTriangle className="h-4 w-4" aria-hidden />}
                </div>
                <div className="min-w-0">
                    <div className="text-sm font-semibold text-foreground">{flagged ? "Account suspended" : "Refreshing account access"}</div>
                    <div className="mt-1 text-sm text-muted-foreground">
                        {subscriptionOnly
                            ? SUBSCRIPTION_SUSPENDED_TEXT
                            : state.suspended
                            ? `This ${state.scope === "partner" ? "partner" : "tenant"} account is suspended. Interactive actions are disabled until access is restored.`
                            : "Checking the latest account status from the backend before allowing protected actions."}
                    </div>
                </div>
            </div>
        </div>
    );
}
