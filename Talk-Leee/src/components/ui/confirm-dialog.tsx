"use client";

import React from "react";
import { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, Loader2 } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { Modal } from "@/components/ui/modal";
import { cn } from "@/lib/utils";

export type ConfirmDialogIntent = "disconnect" | "cancel" | "delete" | "suspend" | "reactivate";

function defaultsForIntent(intent: ConfirmDialogIntent) {
    if (intent === "cancel") {
        return {
            title: "Cancel action",
            description: "This will stop the current operation.",
            confirmLabel: "Cancel",
        };
    }
    if (intent === "delete") {
        return {
            title: "Delete item",
            description: "This action cannot be undone.",
            confirmLabel: "Delete",
        };
    }
    if (intent === "suspend") {
        return {
            title: "Suspend account",
            description: "This is a critical account access change.",
            confirmLabel: "Confirm suspension",
        };
    }
    if (intent === "reactivate") {
        return {
            title: "Reactivate account",
            description: "This will restore access to the account.",
            confirmLabel: "Confirm reactivation",
        };
    }
    return {
        title: "Disconnect",
        description: "This will stop syncing and revoke access for this connection.",
        confirmLabel: "Disconnect",
    };
}

function getWarningIconClasses(intent: ConfirmDialogIntent) {
    if (intent === "suspend") {
        return "border-red-500/20 bg-red-500/10 text-red-700 dark:text-red-300";
    }
    if (intent === "reactivate") {
        return "border-amber-500/20 bg-amber-500/10 text-amber-800 dark:text-amber-300";
    }
    return "border-red-500/20 bg-red-500/10 text-red-700 dark:text-red-300";
}

export function ConfirmDialog({
    open,
    onOpenChange,
    intent = "disconnect",
    title,
    description,
    warningText,
    confirmLabel,
    cancelLabel = "Cancel",
    pendingLabel,
    onConfirm,
    onCancel,
    onError,
    confirmDisabled,
    className,
    showReasonInput,
    reasonValue,
    onReasonChange,
    reasonLabel = "Reason (optional)",
    reasonPlaceholder = "e.g., Account compromised, policy violation",
    reasonMaxLength = 200,
    reasonDisabled = false,
}: {
    open: boolean;
    onOpenChange: (next: boolean) => void;
    intent?: ConfirmDialogIntent;
    title?: string;
    description?: string;
    warningText: string;
    confirmLabel?: string;
    cancelLabel?: string;
    pendingLabel?: string;
    onConfirm: () => void | Promise<void>;
    onCancel?: () => void;
    onError?: (err: unknown) => void;
    confirmDisabled?: boolean;
    className?: string;
    showReasonInput?: boolean;
    reasonValue?: string;
    onReasonChange?: (value: string) => void;
    reasonLabel?: string;
    reasonPlaceholder?: string;
    reasonMaxLength?: number;
    reasonDisabled?: boolean;
}) {
    const [pending, setPending] = useState(false);
    const [inlineError, setInlineError] = useState<string | undefined>(undefined);
    const cancelRef = useRef<HTMLButtonElement | null>(null);
    // One number per confirm. Closing the dialog moves it on, so an answer that
    // arrives later belongs to no open question and changes nothing on screen.
    const attemptRef = useRef(0);

    const defaults = useMemo(() => defaultsForIntent(intent), [intent]);
    const warningIconClasses = useMemo(() => getWarningIconClasses(intent), [intent]);
    const resolvedTitle = title ?? defaults.title;
    const resolvedDescription = description ?? defaults.description;
    const resolvedConfirmLabel = confirmLabel ?? defaults.confirmLabel;
    const resolvedPendingLabel = pendingLabel ?? `${resolvedConfirmLabel}...`;

    // `handleOpenChange` resets the transient state whenever the dialog closes
    // through this component. A parent can also close it by simply flipping the
    // `open` prop (a mutation succeeded elsewhere, a route change, a bulk
    // action), which never reaches that handler — and the dialog would then
    // reopen still spinning, or still showing the previous attempt's error.
    // This is the fallback for exactly that path.
    useEffect(() => {
        if (open) return;
        attemptRef.current += 1;
        // Resetting transient state when a controlled prop closes the dialog:
        // there is no event to hang it off, and it must not run during render.
        // The dialog renders nothing while closed, so no cascade is visible.
        // eslint-disable-next-line react-hooks/set-state-in-effect -- reset on controlled close; no event to hang it off
        setPending(false);
        setInlineError(undefined);
    }, [open]);

    useEffect(() => () => { attemptRef.current += 1; }, []);

    const handleOpenChange = (next: boolean) => {
        if (!next) {
            attemptRef.current += 1;
            setPending(false);
            setInlineError(undefined);
        }
        onOpenChange(next);
    };

    return (
        <Modal
            open={open}
            // Escape and the backdrop wait for the answer, as the Cancel button does.
            onOpenChange={(next) => { if (next || !pending) handleOpenChange(next); }}
            title={resolvedTitle}
            description={resolvedDescription}
            ariaLabel={resolvedTitle}
            initialFocusRef={cancelRef}
            trapFocus
            footer={
                <div className="flex flex-col-reverse gap-2 sm:flex-row sm:justify-end">
                    <Button
                        ref={cancelRef}
                        type="button"
                        variant="ghost"
                        onClick={() => {
                            setInlineError(undefined);
                            onCancel?.();
                            handleOpenChange(false);
                        }}
                        disabled={pending}
                    >
                        {cancelLabel}
                    </Button>
                    <Button
                        type="button"
                        variant="destructive"
                        onClick={() => {
                            if (pending) return;
                            setPending(true);
                            setInlineError(undefined);
                            const attempt = ++attemptRef.current;
                            const current = () => attemptRef.current === attempt;
                            let p: Promise<void>;
                            try {
                                p = Promise.resolve(onConfirm());
                            } catch (err) {
                                p = Promise.reject(err);
                            }
                            p
                                .then(() => { if (current()) handleOpenChange(false); })
                                .catch((err) => {
                                    const msg = err instanceof Error ? err.message : "Action failed. Please try again.";
                                    if (current()) setInlineError(msg);
                                    onError?.(err);
                                })
                                .finally(() => { if (current()) setPending(false); });
                        }}
                        disabled={pending || Boolean(confirmDisabled)}
                    >
                        {pending ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : null}
                        {pending ? resolvedPendingLabel : resolvedConfirmLabel}
                    </Button>
                </div>
            }
        >
            <div className={cn("flex items-start gap-3", className)}>
                <div className={cn("mt-0.5 flex h-9 w-9 items-center justify-center rounded-full border shrink-0", warningIconClasses)}>
                    <AlertTriangle className="h-4 w-4" aria-hidden />
                </div>
                <div className="min-w-0 flex-1">
                    <div className="text-sm font-semibold text-foreground">Warning</div>
                    <div className="mt-1 text-sm text-muted-foreground" role="alert">
                        {warningText}
                    </div>
                    {showReasonInput ? (
                        <div className="mt-4 space-y-2">
                            <Label htmlFor="confirm-reason" className="text-xs">
                                {reasonLabel}
                            </Label>
                            <Input
                                id="confirm-reason"
                                type="text"
                                value={reasonValue ?? ""}
                                onChange={(e) => onReasonChange?.(e.target.value)}
                                placeholder={reasonPlaceholder}
                                maxLength={reasonMaxLength}
                                disabled={reasonDisabled || !open}
                            />
                            <div className="text-xs text-muted-foreground">{(reasonValue ?? "").length}/{reasonMaxLength}</div>
                        </div>
                    ) : null}
                    <div className="mt-3 text-xs text-muted-foreground">Review the details, then confirm to proceed.</div>
                    {inlineError ? (
                        <div className="mt-3 rounded-xl border border-red-500/20 bg-red-500/10 px-3 py-2 text-sm text-red-700 dark:text-red-100" role="alert">
                            {inlineError}
                        </div>
                    ) : null}
                </div>
            </div>
        </Modal>
    );
}
