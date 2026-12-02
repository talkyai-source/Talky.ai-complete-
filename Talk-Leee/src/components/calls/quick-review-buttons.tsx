"use client";

/**
 * Thumbs up / thumbs down, sitting directly beside a recording's play button.
 *
 * WHY THIS EXISTS SEPARATELY FROM THE FULL REVIEW PANEL
 * -----------------------------------------------------
 * goals.md §3 asks for "1-5 rating OR thumbs-up/thumbs-down". We built the
 * five-star panel first and put it on the call DETAIL page only, which meant
 * rating a call cost a page navigation — so in practice nobody rates anything
 * while working through a list of recordings. The judgement happens the moment
 * the audio stops, and the control has to be there at that moment.
 *
 * So this is the fast path: listen, click a thumb, move on. The panel on the
 * call page remains the considered path, for tags and a written comment.
 *
 * IT SHARES STATE WITH THE PANEL, DELIBERATELY
 * ---------------------------------------------
 * Same react-query key (`reviewQueryKey`), so a thumb clicked in the list is
 * already reflected when you open the call, and a rating set in the panel shows
 * as filled in the list. Two controls writing the same row must not disagree
 * about what that row says.
 *
 * IT MUST NOT DESTROY A WRITTEN REVIEW
 * -------------------------------------
 * `submitReview` is a PUT of the whole review. A naive quick-thumb would send
 * `tags: []` and `comment: null` and silently wipe the reviewer's own carefully
 * tagged assessment (a review belongs to one user) — they would have no idea.
 * So the existing tags and comment are read back and resent unchanged; a thumb
 * edits the RATING only. They are read FRESH from the server at the moment of
 * the click, not from the cached answer: another tab or device may have added
 * tags or a comment since this one loaded. If that read fails, nothing is saved.
 */
import { useCallback, useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Loader2, ThumbsDown, ThumbsUp } from "lucide-react";

import { extendedApi, type ConversationReview } from "@/lib/extended-api";
import { isApiClientError } from "@/lib/http-client";
import { reviewQueryKey } from "./conversation-review-panel";

/**
 * Thumbs map onto the same 1-5 scale the panel writes, because the admin view
 * filters and aggregates on `rating` and a separate representation would split
 * the data in two.
 *
 * DOWN = 2, not 1. The management view's "needs listening" queue counts 1s and
 * 2s, so a thumbs-down lands in that queue as intended — while leaving 1
 * available to mean something worse, chosen deliberately in the full panel.
 */
const THUMBS_UP_RATING = 5;
const THUMBS_DOWN_RATING = 2;

/**
 * For every read of the earlier review behind the thumbs: a failed read is shown
 * by the "could not be loaded" line, so the app's toast would repeat it. A
 * session that ended (401) is never claimed and keeps the app's handling.
 */
export const REVIEW_READ_META = {
    inlineError: (err: unknown) => !(isApiClientError(err) && (err.code === "unauthorized" || err.status === 401)),
};

/** The read of the earlier review, made just before a save, failed: nothing was sent. */
class FreshReadFailed extends Error {
    constructor(cause: unknown) {
        super("The earlier review could not be read", { cause });
    }
}

export function QuickReviewButtons({
    callId,
    className = "",
    touchFriendly = false,
    centered = false,
    onSaved,
}: {
    callId: string;
    className?: string;
    touchFriendly?: boolean;
    /** The Call review popup: the thumbs and every line under them sit centred. */
    centered?: boolean;
    onSaved?: (review: ConversationReview) => void;
}) {
    const queryClient = useQueryClient();
    const [error, setError] = useState<string | null>(null);

    const mine = useQuery({
        queryKey: reviewQueryKey(callId),
        queryFn: () => extendedApi.getMyReview(callId),
        enabled: Boolean(callId),
        staleTime: 30_000,
        meta: REVIEW_READ_META,
    });

    const existing = mine.data ?? null;
    // "No earlier review" is a 404 and arrives here as null (getMyReview). Any
    // other failed read leaves the earlier tags and comment unknown, so a save
    // then would send them empty and wipe them.
    const readFailed = mine.isError;

    const save = useMutation({
        mutationKey: ["quickReviewSave", callId],
        mutationFn: async (rating: number) => {
            // Read the earlier review fresh, not from the cached answer: another
            // tab or device may have added tags or a comment since this one
            // loaded, and the save replaces the whole review.
            let latest: ConversationReview | null;
            try {
                latest = await queryClient.fetchQuery({
                    queryKey: reviewQueryKey(callId),
                    queryFn: () => extendedApi.getMyReview(callId),
                    staleTime: 0,
                    retry: false,
                    meta: REVIEW_READ_META,
                });
            } catch (err) {
                // The failed fetch puts the query in error, which shows the
                // "could not be loaded" state with Try again. Nothing is saved.
                throw new FreshReadFailed(err);
            }
            return extendedApi.submitReview(callId, {
                rating,
                // Preserve, never clobber — see the file header.
                tags: latest?.tags ?? [],
                comment: latest?.comment ?? null,
            });
        },
        // The failure is shown in the line under the thumbs, so the app's toast
        // would repeat it. A session that ended (401) keeps the app's handling.
        meta: { inlineError: (err: unknown) => !(isApiClientError(err) && (err.code === "unauthorized" || err.status === 401)) },
        onSuccess: (saved: ConversationReview) => {
            queryClient.setQueryData(reviewQueryKey(callId), saved);
            void queryClient.invalidateQueries({ queryKey: ["conversationReviews", callId] });
            // The admin listing and its aggregates are now stale. Keys must
            // match /admin/reviews exactly or the management view keeps showing
            // yesterday's numbers after someone rates a call.
            void queryClient.invalidateQueries({ queryKey: ["reviewList"] });
            void queryClient.invalidateQueries({ queryKey: ["reviewSummary"] });
            setError(null);
            onSaved?.(saved);
        },
        onError: (err: unknown) => {
            // A failed fresh read is shown by the "could not be loaded" state.
            if (err instanceof FreshReadFailed) return;
            setError(err instanceof Error ? err.message : "Couldn't save your rating");
        },
    });

    const rate = useCallback(
        (rating: number) => {
            if (readFailed) return;
            setError(null);
            save.mutate(rating);
        },
        [readFailed, save],
    );

    const current = existing?.rating ?? 0;
    const isUp = current >= 4;
    const isDown = current > 0 && current <= 2;
    const busy = save.isPending || mine.isLoading;

    const base = `inline-flex ${touchFriendly ? "h-11 w-11" : "h-8 w-8"} items-center justify-center rounded-lg border transition-colors focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50`;
    const idle =
        "border-border bg-background text-muted-foreground hover:bg-accent hover:text-foreground";

    return (
        <div className={`flex min-w-0 flex-col ${centered ? "items-center text-center" : "items-start"} gap-1 ${className}`}>
            <div className="flex items-center gap-1" role="group" aria-label="Rate how the agent handled this call">
                <button
                    type="button"
                    onClick={() => rate(THUMBS_UP_RATING)}
                    disabled={busy || readFailed}
                    aria-pressed={isUp}
                    aria-label={isUp ? "Rated good — click to keep" : "Rate this conversation good"}
                    title={
                        error
                            ? error
                            : isUp
                                ? "You rated this good"
                                : "Good conversation"
                    }
                    className={`${base} ${isUp
                        ? "border-emerald-500/50 bg-emerald-500/10 text-emerald-600 dark:text-emerald-400"
                        : idle
                        }`}
                >
                    {busy && save.variables === THUMBS_UP_RATING ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                        <ThumbsUp className="h-4 w-4" />
                    )}
                </button>

                <button
                    type="button"
                    onClick={() => rate(THUMBS_DOWN_RATING)}
                    disabled={busy || readFailed}
                    aria-pressed={isDown}
                    aria-label={
                        isDown ? "Rated poor — click to keep" : "Rate this conversation poor"
                    }
                    title={
                        error
                            ? error
                            : isDown
                                ? "You rated this poor — it is in the needs-listening queue"
                                : "Something went wrong in this call"
                    }
                    className={`${base} ${isDown
                        ? "border-red-500/50 bg-red-500/10 text-red-600 dark:text-red-400"
                        : idle
                        }`}
                >
                    {busy && save.variables === THUMBS_DOWN_RATING ? (
                        <Loader2 className="h-4 w-4 animate-spin" />
                    ) : (
                        <ThumbsDown className="h-4 w-4" />
                    )}
                </button>
            </div>
            {readFailed ? (
                <>
                    <p role="alert" className="max-w-44 text-[11px] leading-tight text-destructive">Your earlier review could not be loaded.</p>
                    <button
                        type="button"
                        onClick={() => void mine.refetch()}
                        disabled={mine.isFetching}
                        className="inline-flex min-h-8 items-center rounded-lg border border-border bg-background px-3 text-xs font-semibold text-foreground transition-colors hover:bg-accent focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring focus-visible:ring-offset-2 focus-visible:ring-offset-background disabled:cursor-not-allowed disabled:opacity-50"
                    >
                        Try again
                    </button>
                </>
            ) : null}
            {error ? <p role="alert" className="max-w-44 text-[11px] leading-tight text-destructive">{error}</p> : null}
        </div>
    );
}
