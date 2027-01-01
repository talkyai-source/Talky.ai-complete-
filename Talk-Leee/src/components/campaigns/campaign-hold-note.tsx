"use client";

import { useQuery } from "@tanstack/react-query";
import { queryKeys } from "@/lib/api-hooks";
import { dialBlockFor } from "@/lib/campaign-dial-block";
import { dashboardApi, isMinutesExhausted } from "@/lib/dashboard-api";

/**
 * Says when a running campaign is not placing calls, and why, in the Campaigns
 * list. The list answer carries no reason, so each running campaign's stats are
 * read (the same answer its own page shows as "Not dialing: …"). Nothing is read
 * for a campaign that is not running, and a failed read shows nothing.
 *
 * `full` prints the whole sentence (the details window); otherwise a short
 * "Not dialing" under the status, with the reason on hover and for screen readers.
 */
export function CampaignHoldNote({ campaignId, status, full = false }: { campaignId: string; status: string; full?: boolean }) {
    const running = status === "running" || status === "active";
    const stats = useQuery({
        queryKey: queryKeys.campaignStats(campaignId),
        queryFn: () => dashboardApi.getCampaignStats(campaignId),
        enabled: running,
        retry: false,
        meta: { inlineError: () => true },
    });
    // "Out of minutes" can be left over from before a top-up: the minutes status is
    // fresher, and the campaign page trusts it the same way. Read only for that reason.
    const saysOutOfMinutes = (stats.data?.blocking_reason?.code ?? stats.data?.activity?.reason_code) === "out_of_minutes";
    const minutes = useQuery({
        // The same cache entry as inboundQueryKeys.minutesStatus.
        queryKey: ["billing", "minutes-status"] as const,
        queryFn: () => dashboardApi.getMinutesStatus(),
        enabled: running && saysOutOfMinutes,
        retry: false,
        meta: { inlineError: () => true },
    });
    if (!running) return null;
    // Until the minutes status has answered, nothing is claimed about minutes.
    if (saysOutOfMinutes && minutes.isLoading) return null;
    const block = dialBlockFor(status, stats.data?.blocking_reason, stats.data?.activity, minutes.data ? isMinutesExhausted(minutes.data) : undefined);
    // Testing mode is dialing, not held.
    if (!block || block.testing) return null;
    const tone = block.error ? "text-red-600 dark:text-red-400" : "text-amber-700 dark:text-amber-400";
    if (full) {
        return (
            <p role="status" data-testid="campaign-hold-reason" className={`rounded-xl border px-3 py-2 text-sm font-medium ${block.error ? "border-red-500/30 bg-red-500/5" : "border-amber-500/30 bg-amber-500/5"} ${tone}`}>
                {`Not dialing: ${block.message}`}
            </p>
        );
    }
    return (
        <span data-testid="campaign-hold-note" title={`Not dialing: ${block.message}`} className={`mt-0.5 block whitespace-nowrap text-[11px] font-semibold leading-4 ${tone}`}>
            Not dialing<span className="sr-only">{`: ${block.message}`}</span>
        </span>
    );
}
