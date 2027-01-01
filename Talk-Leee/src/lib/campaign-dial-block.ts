/**
 * Why a RUNNING campaign is not placing calls, worked out from the stats answer
 * (GET /campaigns/{id}/stats). One rule for the campaign's own page and the
 * Campaigns list.
 */
import type { CampaignActivity, CampaignBlockingReason } from "@/lib/dashboard-api";

// Normal pacing between calls (mirrors the backend's SELF_CLEARING_CODES): the
// campaign IS dialing, so these never earn a "Not dialing" banner.
const PACING_BLOCK_CODES = new Set([
    "batch_capacity", "call_gap", "tenant_gap", "call_guard_throttled", "call_guard_queued",
]);

// Reasons that stop the WHOLE campaign. The block state is per campaign and
// last-writer-wins, so a per-contact reason (one number's cooldown, DNC, daily
// cap or guard block) must not read as "the campaign is not dialing".
const CAMPAIGN_LEVEL_BLOCK_CODES = new Set([
    "schedule_day_not_allowed", "schedule_outside_window", "out_of_minutes", "metering_unavailable", "plan_limit",
    "max_concurrent_calls", "voice_pipeline_unavailable", "caller_id_not_verified", "line_not_ready",
    "telephony_unavailable", "testing_mode_schedule_bypassed",
]);

export type DialBlock = { message: string; testing: boolean; error: boolean; nextEligibleAt: string | null };

/** Why a RUNNING campaign is not placing calls, from the stats the page polls. */
export function dialBlockFor(
    status: string | undefined,
    reason: CampaignBlockingReason | null | undefined,
    activity: CampaignActivity | null | undefined,
    minutesExhausted?: boolean,
): DialBlock | null {
    if (status !== "running" && status !== "active") return null;
    const code = reason?.code ?? activity?.reason_code ?? null;
    if (code && PACING_BLOCK_CODES.has(code)) return null;
    // Left over from before a Start/Resume: the block state is only cleared
    // by the next placed call, so trust the campaign status instead.
    if (code === "campaign_not_running") return null;
    // Stale after a top-up: the page's own minutes status is fresher.
    if (code === "out_of_minutes" && minutesExhausted === false) return null;
    const waiting = activity?.waiting_on_schedule === true || activity?.state === "waiting_for_calling_window";
    if (code && !waiting && !CAMPAIGN_LEVEL_BLOCK_CODES.has(code)) return null;
    const message = reason?.message?.trim() || (waiting ? "Waiting for the calling window to open." : code);
    if (!message) return null;
    return {
        message,
        testing: code === "testing_mode_schedule_bypassed",
        error: reason?.severity === "error",
        nextEligibleAt: reason?.next_eligible_at ?? activity?.next_eligible_at ?? null,
    };
}
