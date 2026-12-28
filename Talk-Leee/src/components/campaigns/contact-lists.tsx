"use client";

/**
 * Contact lists row — one card per named list (each CSV upload / paste batch is
 * its own list). Each card shows the list name, contact count, an active/inactive
 * toggle (PATCH is_active) and a "Call this list" button (POST call → REAL
 * outbound calls, confirmed first). Active lists get the emerald "active" tint +
 * ring used elsewhere for the active provider; inactive lists are muted.
 *
 * The synthetic "ungrouped" list (NULL-list leads) can't be toggled or called,
 * so those controls are hidden for it.
 *
 * Self-fetching so it can be dropped onto both the /contacts home and the
 * campaign detail page. Fail-soft: a failed fetch shows an inline error strip
 * and never blanks the surrounding page. Toggles are optimistic with
 * revert-on-error + a toast; calls ask in the confirm dialog, then toast the result.
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { Loader2, Phone, Users } from "lucide-react";

import { Button } from "@/components/ui/button";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { Modal } from "@/components/ui/modal";
import { ContactPermissionFields } from "@/components/contacts/contact-permission-fields";
import { useContactPermissionForm } from "@/components/contacts/use-contact-permission-form";
import { contactPermissionBasisLabel, type ContactListPermission } from "@/lib/contact-permission";
import { ErrorState, LoadingState, failedReadRequestId } from "@/components/states/page-states";
import { dashboardApi, ContactList, type ContactPermissionSummary } from "@/lib/dashboard-api";
import { serverHasPermissionSummary } from "@/lib/contact-permission-summary";
import { isApiClientError } from "@/lib/http-client";
import { useNotificationsActions } from "@/lib/notifications-client";
import { CampaignReadinessNotice, useCampaignReadiness } from "@/components/campaigns/campaign-readiness";

export const UNGROUPED_LIST_ID = "ungrouped";

function errText(err: unknown, fallback: string): string {
    return err instanceof Error ? err.message : fallback;
}

const ALREADY_RECORDED_CODE = "contact_permission_already_recorded";
const ALREADY_RECORDED_TEXT = "Permission is already recorded for this list.";

function formatPermissionDate(value: string): string {
    const parsed = new Date(value);
    if (Number.isNaN(parsed.getTime())) return value;
    return parsed.toLocaleDateString("en-GB", { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
}

/** One line about permission to call; nothing when the backend does not send it yet (unknown). */
function permissionLine(permission: ContactListPermission | undefined): string | null {
    if (!permission) return null;
    if (permission.confirmed === false) return "Permission to call not confirmed";
    if (permission.confirmed !== true) return null;
    const when = permission.confirmed_at ?? permission.permission_date;
    const why = permission.basis ? contactPermissionBasisLabel(permission.basis) : "";
    return `Permission confirmed${when ? ` on ${formatPermissionDate(when)}` : ""}${why ? `: ${why}` : ""}`;
}

/** The server's plain-words message of a refusal: `detail.message`, else the error's own text. */
function refusalMessage(err: unknown, fallback: string): string {
    if (isApiClientError(err) && err.details && typeof err.details === "object") {
        const raw = err.details as Record<string, unknown>;
        const detail = raw.detail && typeof raw.detail === "object" ? raw.detail as Record<string, unknown> : raw;
        if (typeof detail.message === "string" && detail.message) return detail.message;
    }
    return errText(err, fallback);
}

function activeStateFromCallError(err: unknown, listId: string): boolean | undefined {
    if (!isApiClientError(err) || !err.details || typeof err.details !== "object") return undefined;
    const raw = err.details as Record<string, unknown>;
    const details = raw.detail && typeof raw.detail === "object"
        ? raw.detail as Record<string, unknown>
        : raw;
    if (typeof details.list_id === "string" && details.list_id !== listId) return undefined;
    return typeof details.is_active === "boolean" ? details.is_active : undefined;
}

export function ContactLists({
    campaignId,
    refreshToken = 0,
    selectedListId = null,
    onSelectList,
    onListsLoaded,
    onCallStarted,
    readOnly = false,
}: {
    campaignId: string;
    /** Bump to force a re-fetch (e.g. after a CSV import). */
    refreshToken?: number;
    /** Currently active filter list id (highlights the matching card). */
    selectedListId?: string | null;
    /** Click a card to filter contacts by that list. Passing the same id again clears it. */
    onSelectList?: (listId: string | null) => void;
    /** Reports the loaded lists to the parent (e.g. for an active-contacts summary). */
    onListsLoaded?: (lists: ContactList[]) => void;
    /** Fired after a "Call this list" enqueues jobs, so the parent can refresh stats. */
    onCallStarted?: () => void;
    /** A role that may not change the campaign sees the lists without switches or calling (QA F1-21). */
    readOnly?: boolean;
}) {
    const { create: createNotification } = useNotificationsActions();
    const [lists, setLists] = useState<ContactList[]>([]);
    const [loading, setLoading] = useState(true);
    const [error, setError] = useState("");
    const [errorRequestId, setErrorRequestId] = useState<string | undefined>();
    const [togglingId, setTogglingId] = useState<string | null>(null);
    const [callingId, setCallingId] = useState<string | null>(null);
    // The list the "Call this list" dialog is asking about.
    const [callTarget, setCallTarget] = useState<ContactList | null>(null);
    // The list the "Confirm permission" dialog is for.
    const [permissionTarget, setPermissionTarget] = useState<ContactList | null>(null);
    const [savingPermission, setSavingPermission] = useState(false);
    const [permissionNotice, setPermissionNotice] = useState("");
    // Set after the server refused the Ungrouped confirmation as changed (409): this open dialog holds an old count, so it cannot save again.
    const [permissionStale, setPermissionStale] = useState(false);
    // null = the server has no summary (older server): the page then looks as it did before.
    const [summary, setSummary] = useState<ContactPermissionSummary | null>(null);
    const permissionForm = useContactPermissionForm();
    const readiness = useCampaignReadiness([campaignId], lists.some((list) => list.id !== UNGROUPED_LIST_ID));

    // Keep callbacks in refs so they aren't effect dependencies (parents often
    // pass fresh closures each render). Assigning during render reads/writes a
    // ref outside an effect/handler, so update it in an effect instead.
    const loadedCb = useRef(onListsLoaded);
    useEffect(() => {
        loadedCb.current = onListsLoaded;
    });

    const load = useCallback(async () => {
        try {
            setLoading(true);
            setError("");
            const data = await dashboardApi.listContactLists(campaignId);
            // An answer that is not a list is a failed read, not an empty one.
            if (!Array.isArray(data)) throw new Error("Failed to load contact lists");
            // An older server has no summary route and is never asked for it.
            const nextSummary = serverHasPermissionSummary(data)
                ? await dashboardApi.getContactPermissionSummary(campaignId) : null;
            setLists(data);
            setSummary(nextSummary ?? null);
        } catch (err) {
            setError("Failed to load contact lists");
            setErrorRequestId(failedReadRequestId(err));
        } finally {
            setLoading(false);
        }
    }, [campaignId]);

    useEffect(() => {
        // Fetch on mount and whenever campaignId/refreshToken change; load()
        // sets loading/error/lists internally as the async request resolves.
        // eslint-disable-next-line react-hooks/set-state-in-effect -- async data fetch on mount/refresh, not derivable during render
        void load();
    }, [load, refreshToken]);

    // Report every lists change up (initial load, toggles, refreshes).
    useEffect(() => {
        loadedCb.current?.(lists);
    }, [lists]);

    async function handleToggle(list: ContactList) {
        if (list.id === UNGROUPED_LIST_ID || togglingId) return;
        const next = !list.is_active;
        setTogglingId(list.id);
        // Optimistic flip.
        setLists((prev) => prev.map((l) => (l.id === list.id ? { ...l, is_active: next } : l)));
        try {
            const updated = await dashboardApi.updateContactList(list.id, next);
            setLists((prev) => prev.map((l) => (l.id === list.id ? { ...l, ...updated } : l)));
            createNotification({
                type: "success",
                title: next ? "List activated" : "List paused",
                message: `“${list.name}” is now ${next ? "active" : "inactive"}.`,
            });
        } catch (err) {
            // Revert to the server-truth value we started from.
            setLists((prev) => prev.map((l) => (l.id === list.id ? { ...l, is_active: list.is_active } : l)));
            createNotification({
                type: "error",
                title: "Couldn't update list",
                message: errText(err, "The active state was reverted."),
            });
        } finally {
            setTogglingId(null);
        }
    }

    function openPermissionDialog(list: ContactList) {
        permissionForm.reset();
        setPermissionNotice("");
        setPermissionStale(false);
        setPermissionTarget(list);
    }

    function closePermissionDialog() {
        permissionForm.reset();
        setPermissionNotice("");
        setPermissionStale(false);
        setPermissionTarget(null);
    }

    // Reads the lists and the summary again behind an open dialog, without the loading flash that would close it.
    async function refreshQuietly() {
        try {
            const fresh = await dashboardApi.listContactLists(campaignId);
            const nextSummary = serverHasPermissionSummary(fresh)
                ? await dashboardApi.getContactPermissionSummary(campaignId) : null;
            if (Array.isArray(fresh)) setLists(fresh);
            setSummary(nextSummary ?? null);
        } catch {
            /* the cards keep their last state; the message in the dialog still tells the person */
        }
    }

    async function handleSaveUngroupedPermission(list: ContactList, confirmation: NonNullable<ReturnType<typeof permissionForm.require>>) {
        setSavingPermission(true);
        setPermissionNotice("");
        try {
            // The fingerprint loaded WITH the list on screen, never read again at the click:
            // it must stand for the contacts the person saw.
            const result = await dashboardApi.confirmUngroupedPermission(
                campaignId, confirmation, list.contact_count, summary?.ungrouped_token,
            );
            closePermissionDialog();
            await refreshQuietly();
            createNotification({
                type: "success",
                title: "Permission saved",
                message: result?.message || "Permission recorded.",
            });
        } catch (err) {
            if (isApiClientError(err) && err.status === 409) {
                setPermissionNotice(refusalMessage(err, "The contacts changed. Check them and confirm again."));
                setPermissionStale(true);
                await refreshQuietly();
            } else if (!permissionForm.showServerError(err)) {
                setPermissionNotice(refusalMessage(err, "Could not save the confirmation."));
            }
        } finally {
            setSavingPermission(false);
        }
    }

    async function handleSavePermission() {
        if (!permissionTarget || savingPermission || permissionStale) return;
        const confirmation = permissionForm.require();
        if (!confirmation) return;
        const list = permissionTarget;
        if (list.id === UNGROUPED_LIST_ID) {
            await handleSaveUngroupedPermission(list, confirmation);
            return;
        }
        setSavingPermission(true);
        setPermissionNotice("");
        try {
            const updated = await dashboardApi.recordContactListPermission(list.id, confirmation);
            setLists((prev) => prev.map((l) => (l.id === list.id ? { ...l, ...updated } : l)));
            closePermissionDialog();
            if (updated?.message) {
                createNotification({ type: "success", title: "Permission saved", message: updated.message });
            }
        } catch (err) {
            const code = isApiClientError(err) ? err.code : "";
            if (code === ALREADY_RECORDED_CODE || (isApiClientError(err) && err.status === 409)) {
                setPermissionNotice(ALREADY_RECORDED_TEXT);
                // Refresh the cards behind the dialog without the loading flash that would close it.
                try {
                    const fresh = await dashboardApi.listContactLists(campaignId);
                    if (Array.isArray(fresh)) setLists(fresh);
                } catch {
                    /* the cards keep their last state; the message above still tells the person */
                }
            } else if (!permissionForm.showServerError(err)) {
                setPermissionNotice(errText(err, "Could not save the confirmation."));
            }
        } finally {
            setSavingPermission(false);
        }
    }

    async function handleCall(list: ContactList) {
        if (list.id === UNGROUPED_LIST_ID || callingId) return;
        // The route is read again every few seconds, so it can stop being ready
        // while the question is open. Say so there; a silent close reads as "calling".
        if (!readiness.ready) throw new Error(readiness.checking ? "The phone line is being checked. Try again in a moment." : readiness.reason ?? "The calling route is not ready.");
        setCallingId(list.id);
        try {
            const res = await dashboardApi.callContactList(list.id);
            // Starting a list activates it first. Reconcile from the response
            // even when this component is used on /contacts without a parent
            // refresh callback.
            setLists((current) => current.map((item) => (
                item.id === list.id ? { ...item, is_active: res.is_active } : item
            )));
            createNotification({
                type: res.jobs_enqueued > 0 ? "success" : "warning",
                title: res.jobs_enqueued > 0 ? "Calls started" : "No calls placed",
                message:
                    res.message ||
                    `${res.jobs_enqueued} call${res.jobs_enqueued === 1 ? "" : "s"} queued from ${res.eligible_count} eligible contact${res.eligible_count === 1 ? "" : "s"}.`,
            });
            onCallStarted?.();
        } catch (err) {
            // The backend deliberately returns 503 when activation committed
            // but enqueue failed. Its structured `is_active` value is server
            // truth; reverting to the pre-click UI would lie to the operator.
            const active = activeStateFromCallError(err, list.id);
            if (active !== undefined) {
                setLists((current) => current.map((item) => (
                    item.id === list.id ? { ...item, is_active: active } : item
                )));
            }
            createNotification({
                type: "error",
                title: "Couldn't start calls",
                message: errText(err, "The list was not called."),
            });
        } finally {
            setCallingId(null);
        }
    }

    if (loading) {
        return <LoadingState title="Loading contact lists…" />;
    }

    // Fail-soft: an error state in this panel, but never a blanked page.
    if (error) {
        return <ErrorState message={error} requestId={errorRequestId} onRetry={load} />;
    }

    if (lists.length === 0) return null;

    return (
        <div className="space-y-2">
            <div className="flex items-center justify-between">
                <h3 className="text-sm font-semibold text-foreground">Contact lists</h3>
                {selectedListId && (
                    <button
                        type="button"
                        onClick={() => onSelectList?.(null)}
                        className="text-xs font-medium text-emerald-700 hover:underline dark:text-emerald-400"
                    >
                        Show all contacts
                    </button>
                )}
            </div>
            {lists.some((list) => list.id !== UNGROUPED_LIST_ID) && <CampaignReadinessNotice readiness={readiness} />}
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-2 lg:grid-cols-3">
                {lists.map((list) => {
                    const active = list.is_active;
                    const isUngrouped = list.id === UNGROUPED_LIST_ID;
                    const selected = selectedListId === list.id;
                    return (
                        <div
                            key={list.id}
                            className={`flex flex-col justify-between rounded-2xl border p-4 shadow-sm transition-colors ${
                                active
                                    ? "border-emerald-500/40 bg-emerald-500/5"
                                    : "border-border bg-muted/40"
                            } ${selected ? "ring-2 ring-emerald-500/60" : active ? "ring-1 ring-emerald-500/20" : ""}`}
                        >
                            <button
                                type="button"
                                onClick={() => onSelectList?.(selected ? null : list.id)}
                                className="group text-left"
                                title="Filter contacts by this list"
                            >
                                <div className="flex items-start justify-between gap-2">
                                    <span className="line-clamp-2 text-sm font-semibold text-foreground group-hover:underline">
                                        {list.name}
                                    </span>
                                    {!isUngrouped && (
                                        <span
                                            className={`shrink-0 rounded-full border px-2 py-0.5 text-[11px] font-semibold ${
                                                active
                                                    ? "border-emerald-500/30 bg-emerald-500/10 text-emerald-700 dark:text-emerald-300"
                                                    : "border-border bg-muted text-muted-foreground"
                                            }`}
                                        >
                                            {active ? "Active" : "Inactive"}
                                        </span>
                                    )}
                                </div>
                                <div className="mt-2 flex items-center gap-1.5 text-xs text-muted-foreground">
                                    <Users className="h-3.5 w-3.5" />
                                    <span className="tabular-nums">
                                        {list.contact_count.toLocaleString()} contact{list.contact_count === 1 ? "" : "s"}
                                    </span>
                                </div>
                            </button>
                            {permissionLine(list.permission) ? (
                                <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-xs">
                                    <span className={list.permission?.confirmed ? "text-muted-foreground" : "font-medium text-amber-700 dark:text-amber-400"}>
                                        {permissionLine(list.permission)}
                                    </span>
                                    {list.permission?.confirmed === false && (!isUngrouped || summary !== null) && !readOnly && (
                                        <Button size="sm" variant="outline" onClick={() => openPermissionDialog(list)}>
                                            Confirm permission
                                        </Button>
                                    )}
                                </div>
                            ) : null}

                            {!isUngrouped && !readOnly && (
                                <div className="mt-4 flex items-center justify-between gap-2">
                                    {/* Active/inactive toggle */}
                                    <button
                                        type="button"
                                        role="switch"
                                        aria-checked={active}
                                        aria-label={`Set “${list.name}” ${active ? "inactive" : "active"}`}
                                        disabled={togglingId === list.id}
                                        onClick={() => void handleToggle(list)}
                                        className={`relative inline-flex h-6 w-11 shrink-0 items-center rounded-full transition-colors disabled:opacity-60 ${
                                            active ? "bg-emerald-500" : "bg-muted-foreground/30"
                                        }`}
                                    >
                                        <span
                                            className={`inline-block h-5 w-5 transform rounded-full bg-white shadow transition-transform ${
                                                active ? "translate-x-5" : "translate-x-0.5"
                                            }`}
                                        />
                                    </button>

                                    <Button
                                        size="sm"
                                        variant={active ? "default" : "outline"}
                                        disabled={Boolean(callingId) || !readiness.ready}
                                        onClick={() => setCallTarget(list)}
                                    >
                                        {callingId === list.id ? (
                                            <Loader2 className="h-4 w-4 animate-spin" />
                                        ) : (
                                            <Phone className="h-4 w-4" />
                                        )}
                                        Call this list
                                    </Button>
                                </div>
                            )}
                            {isUngrouped && (
                                <p className="mt-4 text-[11px] text-muted-foreground">
                                    {summary !== null
                                        ? "Contacts added without a list."
                                        : "Leads not tied to an uploaded list. Import a CSV to group them."}
                                </p>
                            )}
                        </div>
                    );
                })}
            </div>
            <Modal
                open={permissionTarget !== null}
                onOpenChange={(open) => { if (!open && !savingPermission) closePermissionDialog(); }}
                title="Confirm permission"
                description={permissionTarget
                    ? `“${permissionTarget.name}”: ${permissionTarget.contact_count.toLocaleString()} contact${permissionTarget.contact_count === 1 ? "" : "s"}`
                    : undefined}
                size="lg"
                footer={(
                    <div className="flex justify-end gap-2">
                        <Button variant="ghost" onClick={closePermissionDialog} disabled={savingPermission}>Cancel</Button>
                        <Button onClick={() => void handleSavePermission()} disabled={savingPermission || permissionStale}>
                            {savingPermission ? <Loader2 className="h-4 w-4 animate-spin" /> : null}
                            Save confirmation
                        </Button>
                    </div>
                )}
            >
                {summary?.queues_on_confirm ? (
                    <p className="mb-3 text-sm font-medium text-foreground">
                        This campaign is running: saving queues these contacts for calling.
                    </p>
                ) : null}
                <ContactPermissionFields idPrefix="list-permission" disabled={savingPermission} {...permissionForm.fieldProps} />
                {permissionNotice ? <p role="alert" className="mt-3 text-sm text-destructive">{permissionNotice}</p> : null}
                {permissionStale ? <p className="mt-2 text-sm text-muted-foreground">Close this and open it again to confirm the contacts as they are now.</p> : null}
            </Modal>
            {/* handleCall reports the request's result as a toast, so the dialog
                closes once it has answered. It rejects only before anything was
                sent (the route is not ready), and the dialog shows that reason. */}
            <ConfirmDialog
                open={callTarget !== null}
                onOpenChange={(open) => { if (!open) setCallTarget(null); }}
                intent="cancel"
                title="Call this list"
                description=""
                warningText={callTarget
                    ? `Call all eligible contacts in “${callTarget.name}” now?\n\n` +
                      "This places REAL outbound calls immediately — just like starting the campaign."
                    : ""}
                className="whitespace-pre-line"
                confirmLabel="Call this list"
                onConfirm={() => (callTarget ? handleCall(callTarget) : undefined)}
            />
        </div>
    );
}

/**
 * Compact active-contacts summary for the campaign start surface — shows which
 * lists are active and their total contacts, with a "View more" that expands
 * to the per-list breakdown / links out to the full lists row.
 */
export function ActiveContactsSummary({
    lists,
    onViewMore,
}: {
    lists: ContactList[];
    onViewMore?: () => void;
}) {
    const [expanded, setExpanded] = useState(false);
    const activeLists = lists.filter((l) => l.is_active);
    const activeContacts = activeLists.reduce((sum, l) => sum + (l.contact_count || 0), 0);

    if (lists.length === 0) return null;

    return (
        <div className="rounded-2xl border border-emerald-500/30 bg-emerald-500/5 p-4 shadow-sm">
            <div className="flex items-center justify-between gap-3">
                <div className="flex items-center gap-2.5">
                    <div className="rounded-lg bg-emerald-500/10 p-2">
                        <Users className="h-5 w-5 text-emerald-600 dark:text-emerald-400" />
                    </div>
                    <div>
                        <p className="text-lg font-bold tabular-nums text-emerald-700 dark:text-emerald-300">
                            {activeContacts.toLocaleString()}
                        </p>
                        <p className="text-xs text-muted-foreground">
                            active contact{activeContacts === 1 ? "" : "s"} across {activeLists.length} of {lists.length} list{lists.length === 1 ? "" : "s"} — these get dialed on Start
                        </p>
                    </div>
                </div>
                <button
                    type="button"
                    onClick={() => {
                        setExpanded((v) => !v);
                        onViewMore?.();
                    }}
                    className="shrink-0 text-xs font-semibold text-emerald-700 hover:underline dark:text-emerald-400"
                >
                    {expanded ? "Hide" : "View more"}
                </button>
            </div>

            {expanded && (
                <ul className="mt-3 space-y-1 border-t border-emerald-500/20 pt-3">
                    {lists.map((l) => (
                        <li key={l.id} className="flex items-center justify-between text-xs">
                            <span className="flex items-center gap-2">
                                <span
                                    className={`h-2 w-2 rounded-full ${l.is_active ? "bg-emerald-500" : "bg-muted-foreground/40"}`}
                                    aria-hidden
                                />
                                <span className={l.is_active ? "text-foreground" : "text-muted-foreground"}>{l.name}</span>
                            </span>
                            <span className="tabular-nums text-muted-foreground">
                                {l.contact_count.toLocaleString()}
                            </span>
                        </li>
                    ))}
                </ul>
            )}
        </div>
    );
}
