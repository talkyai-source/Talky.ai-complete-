"use client";

import { useCallback, useEffect, useState } from "react";
import { Loader2, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Select } from "@/components/ui/select";
import { OutboundNoticePlacement } from "@/components/settings/recording-notice-placement";
import { ErrorState, failedReadMessage, failedReadRequestId } from "@/components/states/page-states";
import { sharedHttpClient } from "@/lib/api";
import { isApiClientError } from "@/lib/http-client";
import { useNotificationsActions } from "@/lib/notifications-client";
import { clampIntText } from "@/lib/number-text";
import { cn } from "@/lib/utils";

export type RecordingConsentMode = "disabled" | "one_party" | "two_party";

export type RecordingPolicy = {
    configured: boolean;
    default_consent_mode?: RecordingConsentMode | null;
    announcement_text?: string | null;
    opt_out_dtmf_digit?: string | null;
    two_party_country_codes?: string[];
    retention_days?: number | null;
    updated_at?: string | null;
    /** Absent on a server that cannot choose where the outgoing notice is said. */
    outbound_notice_placement?: "own_sentence_first" | "in_opening" | null;
    outbound_notice_own_sentence?: string | null;
    effect: string;
};

export type RecordingPolicyInput = {
    default_consent_mode: RecordingConsentMode;
    announcement_text?: string | null;
    opt_out_dtmf_digit?: string | null;
    two_party_country_codes: string[];
    retention_days: number;
};

function parseCodes(text: string): string[] {
    return text
        .split(/[,\s]+/)
        .map((c) => c.trim().toUpperCase())
        .filter(Boolean);
}

function formatError(err: unknown) {
    if (isApiClientError(err)) return err.message;
    return err instanceof Error ? err.message : "Request failed";
}

export async function fetchRecordingPolicy(signal?: AbortSignal): Promise<RecordingPolicy> {
    const policy = (await sharedHttpClient().request({ path: "/recordings/policy", timeoutMs: 12_000, signal })) as RecordingPolicy;
    // An answer that does not say whether a policy is saved is a failed read.
    if (typeof policy?.configured !== "boolean") throw new Error();
    return policy;
}

export async function saveRecordingPolicy(input: RecordingPolicyInput): Promise<RecordingPolicy> {
    return (await sharedHttpClient().request({ path: "/recordings/policy", method: "PUT", body: input, timeoutMs: 12_000 })) as RecordingPolicy;
}

const MODE_LABELS: Record<RecordingConsentMode, string> = {
    disabled: "Do not record calls",
    one_party: "Record without a spoken notice (one-party consent)",
    two_party: "Record with a spoken notice (two-party consent)",
};

export function RecordingPolicyView({
    policy,
    isLoading,
    error,
    requestId,
    canEdit,
    onSave,
    onRetry,
    saving,
    onPlacementSaved,
}: {
    policy: RecordingPolicy | undefined;
    isLoading?: boolean;
    /** The policy read failed. No form is shown: its defaults may be untrue. */
    error?: string | null;
    /** The server's reference for the failed read, when it sent one. */
    requestId?: string;
    onRetry?: () => void | Promise<void>;
    canEdit: boolean;
    onSave: (input: RecordingPolicyInput) => Promise<unknown>;
    saving?: boolean;
    onPlacementSaved?: (p: RecordingPolicy) => void;
}) {
    const [draft, setDraft] = useState<Partial<RecordingPolicyInput>>({});
    const [saveError, setSaveError] = useState<string | null>(null);
    // What the user typed, kept as text until blur or save (null = untouched).
    const [codesTyped, setCodesTyped] = useState<string | null>(null);
    const [retentionTyped, setRetentionTyped] = useState<string | null>(null);

    const effective: RecordingPolicyInput = {
        // No saved policy = recorded with a spoken notice (backend rule since 18 Nov 2026).
        // The form starts on what is in force; "Do not record calls" must be chosen.
        default_consent_mode: policy?.default_consent_mode ?? "two_party",
        announcement_text: policy?.announcement_text ?? "",
        opt_out_dtmf_digit: policy?.opt_out_dtmf_digit ?? "",
        two_party_country_codes: policy?.two_party_country_codes ?? [],
        retention_days: policy?.retention_days ?? 90,
        ...draft,
    };
    const codesText = codesTyped ?? effective.two_party_country_codes.join(", ");
    const retentionText = retentionTyped ?? String(effective.retention_days);
    const dirty = Object.keys(draft).length > 0 || codesTyped !== null || retentionTyped !== null;
    const commitCodes = () => {
        if (codesTyped === null) return;
        const codes = parseCodes(codesTyped);
        setDraft((d) => ({ ...d, two_party_country_codes: codes }));
        setCodesTyped(null);
    };
    const commitRetention = () => {
        if (retentionTyped === null) return;
        const days = clampIntText(retentionTyped, 1, 3650, 90);
        setDraft((d) => ({ ...d, retention_days: days }));
        setRetentionTyped(null);
    };

    const save = async () => {
        setSaveError(null);
        try {
            await onSave({
                default_consent_mode: effective.default_consent_mode,
                announcement_text: (effective.announcement_text ?? "").trim() || null,
                opt_out_dtmf_digit: (effective.opt_out_dtmf_digit ?? "").trim() || null,
                two_party_country_codes: codesTyped !== null ? parseCodes(codesTyped) : effective.two_party_country_codes,
                retention_days: retentionTyped !== null ? clampIntText(retentionTyped, 1, 3650, 90) : effective.retention_days,
            });
            setDraft({});
            setCodesTyped(null);
            setRetentionTyped(null);
        } catch (err) {
            setSaveError(formatError(err));
        }
    };

    if (error) {
        return <ErrorState message={error} requestId={requestId} onRetry={onRetry} />;
    }

    return (
        <Card data-testid="recording-policy">
            <CardHeader>
                <CardTitle className="flex items-center gap-2">
                    <ShieldCheck className="h-5 w-5" aria-hidden /> Call recording policy
                </CardTitle>
                <CardDescription>
                    With no saved policy, calls are recorded and the agent speaks a recording notice first; an incoming line is recorded only while its own &quot;Record inbound calls&quot; switch is on. This is a legal statement about the jurisdictions you call, so only tenant admins can change it.
                </CardDescription>
            </CardHeader>
            <CardContent className="space-y-4">
                {isLoading && !policy ? <div className="h-4 w-1/2 animate-pulse rounded bg-foreground/10" /> : null}

                {policy ? (
                    <div
                        className={cn(
                            "rounded-2xl border p-4 text-sm",
                            policy.configured ? "border-emerald-500/30 bg-emerald-500/10" : "border-amber-500/30 bg-amber-500/10"
                        )}
                        data-testid="recording-policy-effect"
                    >
                        {policy.effect}
                        {policy.updated_at ? <span className="ml-2 text-xs text-muted-foreground">Updated {new Date(policy.updated_at).toLocaleString()}</span> : null}
                    </div>
                ) : null}

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-2">
                    <div className="space-y-1 sm:col-span-2">
                        <Label className="text-xs">Consent mode</Label>
                        <Select
                            value={effective.default_consent_mode}
                            onChange={(v) => setDraft((d) => ({ ...d, default_consent_mode: v as RecordingConsentMode }))}
                            ariaLabel="Recording consent mode"
                            disabled={!canEdit}
                        >
                            {(Object.keys(MODE_LABELS) as RecordingConsentMode[]).map((mode) => (
                                <option key={mode} value={mode}>
                                    {MODE_LABELS[mode]}
                                </option>
                            ))}
                        </Select>
                        <div className="text-xs text-muted-foreground">
                            One-party: no notice, lawful only where you and your callees are in one-party jurisdictions; the notice is still spoken to a callee in a two-party country (the platform&apos;s list or yours) and when the callee&apos;s country is not known. Two-party: the notice is spoken first when the list below is empty, when the callee&apos;s country is on it, or when the callee&apos;s country is not known.
                        </div>
                    </div>

                    <div className="space-y-1 sm:col-span-2">
                        <Label className="text-xs" htmlFor="rp-announcement">Spoken notice (two-party)</Label>
                        <Input
                            id="rp-announcement"
                            placeholder="This call may be recorded for quality and training."
                            value={effective.announcement_text ?? ""}
                            onChange={(e) => setDraft((d) => ({ ...d, announcement_text: e.target.value }))}
                            disabled={!canEdit || effective.default_consent_mode !== "two_party"}
                        />
                    </div>

                    {policy ? <OutboundNoticePlacement policy={policy} canEdit={canEdit} formDirty={dirty} onSaved={onPlacementSaved} /> : null}

                    <div className="space-y-1">
                        <Label className="text-xs" htmlFor="rp-countries">Countries needing the notice</Label>
                        <Input
                            id="rp-countries"
                            placeholder="GB, DE, US-CA"
                            value={codesText}
                            onChange={(e) => setCodesTyped(e.target.value)}
                            onBlur={commitCodes}
                            disabled={!canEdit || effective.default_consent_mode !== "two_party"}
                        />
                    </div>

                    <div className="grid grid-cols-2 gap-3">
                        <div className="space-y-1">
                            <Label className="text-xs" htmlFor="rp-dtmf">Opt-out key</Label>
                            <Input
                                id="rp-dtmf"
                                maxLength={1}
                                pattern="[0-9*#]"
                                value={effective.opt_out_dtmf_digit ?? ""}
                                // A key press does nothing (DTMF_OPT_OUT_SUPPORTED = False in the backend): shown, never editable.
                                disabled
                                aria-describedby="rp-dtmf-help"
                            />
                            <div id="rp-dtmf-help" className="text-xs text-muted-foreground">
                                No effect in this release: callers cannot opt out by pressing a key.
                            </div>
                        </div>
                        <div className="space-y-1">
                            <Label className="text-xs" htmlFor="rp-retention">Keep for (days)</Label>
                            <Input
                                id="rp-retention"
                                type="number"
                                min={1}
                                max={3650}
                                value={retentionText}
                                onChange={(e) => setRetentionTyped(e.target.value)}
                                onBlur={commitRetention}
                                disabled={!canEdit}
                            />
                        </div>
                    </div>
                </div>

                <div className="flex flex-wrap items-center justify-between gap-2">
                    <div className="text-xs text-red-700 dark:text-red-400">{saveError}</div>
                    {canEdit ? (
                        <Button type="button" disabled={!dirty || saving || !policy} onClick={() => void save()} data-testid="recording-policy-save">
                            {saving ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
                            Save policy
                        </Button>
                    ) : (
                        <span className="text-xs text-muted-foreground">Only tenant admins can change this.</span>
                    )}
                </div>
            </CardContent>
        </Card>
    );
}

export function RecordingPolicySection({ canEdit }: { canEdit: boolean }) {
    const { create: createNotification } = useNotificationsActions();
    const [policy, setPolicy] = useState<RecordingPolicy | undefined>(undefined);
    const [isLoading, setIsLoading] = useState(true);
    const [error, setError] = useState<string | null>(null);
    const [errorRequestId, setErrorRequestId] = useState<string | undefined>(undefined);
    const [saving, setSaving] = useState(false);

    const load = useCallback((signal?: AbortSignal) => fetchRecordingPolicy(signal)
        .then((p) => {
            setPolicy(p);
            setError(null);
        })
        .catch((err) => {
            if (signal?.aborted) return;
            setError(failedReadMessage(err, "Request failed"));
            setErrorRequestId(failedReadRequestId(err));
        })
        .finally(() => {
            if (!signal?.aborted) setIsLoading(false);
        }), []);

    useEffect(() => {
        const ctrl = new AbortController();
        void load(ctrl.signal);
        return () => ctrl.abort();
    }, [load]);

    const onSave = async (input: RecordingPolicyInput) => {
        setSaving(true);
        try {
            const saved = await saveRecordingPolicy(input);
            setPolicy(saved);
            createNotification({ type: "success", title: "Recording policy saved", message: saved.effect });
            return saved;
        } finally {
            setSaving(false);
        }
    };

    // Remount the form when the server hands back a new policy version so any
    // stale draft is discarded without syncing state inside an effect.
    return (
        <RecordingPolicyView
            key={policy?.updated_at ?? "unconfigured"}
            policy={policy}
            isLoading={isLoading}
            error={error}
            requestId={errorRequestId}
            canEdit={canEdit}
            onSave={onSave}
            onRetry={() => load()}
            saving={saving}
            onPlacementSaved={setPolicy}
        />
    );
}
