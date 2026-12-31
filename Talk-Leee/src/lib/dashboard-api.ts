import type { MinutesState } from "@/lib/minutes-allowance";
import type { CampaignVoiceSettingsValue } from "@/components/realtime/types";
import { sharedHttpClient } from "@/lib/api";
import { isApiClientError } from "@/lib/http-client";
import type { CampaignBrief } from "@/lib/campaign-brief";
import type { ContactListPermission, ContactPermission } from "@/lib/contact-permission";

// Dashboard Types
export interface DashboardSummary {
    timezone?: string;
    total_calls: number;
    answered_calls: number;
    failed_calls: number;
    minutes_used: number | null;
    // Plan allowance — Hisham's dashboard renders this in the usage gauge.
    // Optional for back-compat with older backends that don't return it.
    minutes_included?: number | null;
    minutes_remaining: number | null;
    minutes_state?: MinutesState;
    active_campaigns: number;

    // Live + monthly aggregate fields exposed by /dashboard/summary.
    // Optional so the type stays compatible with older deployments;
    // page.tsx falls back to 0 when the field is missing.
    active_calls?: number;
    avg_call_duration_seconds?: number;
    queued_jobs?: number;
    outcome_breakdown?: Record<string, number>;
}

// Tenant monthly call-minute quota — drives the remaining-minutes display
// and the disabled state of the Start button. `unlimited` (allocated 0)
// is the field to branch on; remaining_minutes is 0 in that case.
export interface MinutesStatus {
    allocated: number;
    used_minutes: number;
    remaining_minutes: number;
    unlimited: boolean;
    exhausted: boolean;
}

// What GET /campaigns/{id}/stats returns under `blocking_reason`: the dialer's
// current structured reason for not placing calls (backend BlockReason.to_dict()).
export interface CampaignBlockingReason {
    code: string;
    message: string;
    severity?: string;
    stage?: string;
    next_eligible_at?: string | null;
    retry_after_seconds?: number | null;
}

// ...and under `activity` (backend `_campaign_activity`).
export interface CampaignActivity {
    state: string;
    work_remaining: boolean;
    waiting_on_schedule: boolean;
    schedule_override_active: boolean;
    reason_code: string | null;
    next_eligible_at: string | null;
}

/**
 * Whether the tenant's monthly minute quota is exhausted — the same signal
 * that gates outbound Start (`outOfMinutes` above) and, on the inbound side,
 * the admission reservation the call-guard takes before answer
 * (`backend/app/domain/services/telephony/inbound_admission.py:1071-1087`
 * reads this tenant's `minutes_allocated` against product-wide accounted
 * usage regardless of call direction). `unlimited` tenants are never
 * exhausted; a missing/unloaded status is treated as not exhausted rather
 * than guessed.
 */
export function isMinutesExhausted(status: MinutesStatus | null | undefined): boolean {
    return Boolean(status) && !status!.unlimited && status!.exhausted;
}

// Campaign Types
export interface Campaign {
    id: string;
    name: string;
    description?: string;
    status: string;
    /** Explicit call direction; absent on historical outbound campaigns. */
    direction?: "inbound" | "outbound";
    system_prompt: string;
    voice_id: string;
    tts_provider?: string | null;   // per-campaign TTS engine; null = tenant global
    max_concurrent_calls: number;
    total_leads: number;
    calls_completed: number;
    calls_failed: number;
    created_at: string;
    /** The campaign's version; editors send it back as `expected_updated_at`. */
    updated_at?: string | null;
    started_at?: string;
    completed_at?: string;
    script_config?: CampaignVoiceSettingsValue & {
        persona_type?: PersonaType;
        company_name?: string;
        agent_names?: string[];
        agent_name_genders?: Record<string, string>;
        campaign_slots?: Record<string, unknown>;
        additional_instructions?: string;
        campaign_brief?: CampaignBrief;
    };
    // Per-campaign calling hours + timezone (Phase 3c-v2). Null/absent = tenant default.
    calling_config?: CampaignCallingSchedule | null;
}

export type PersonaType = "lead_gen" | "customer_support" | "receptionist";

/** Per-campaign calling hours + timezone. All fields optional; the dialer
 *  overlays whatever is set onto the tenant default. `ignore_schedule` is the
 *  client's "call anytime" override — the UI still warns out-of-hours. */
export interface CampaignCallingSchedule {
    timezone?: string | null;
    time_window_start?: string | null;   // "HH:MM"
    time_window_end?: string | null;     // "HH:MM"
    allowed_days?: number[] | null;      // 0=Mon … 6=Sun
    ignore_schedule?: boolean;
}

/** Where one enforced schedule field comes from (GET /campaigns/{id}). */
export type CampaignScheduleSource = "campaign" | "account" | "platform_default";

/**
 * The schedule the dialer enforces for one campaign, as GET /campaigns/{id}
 * sends it (backend describe_schedule). Null when the server's side read failed.
 */
export interface CampaignEffectiveSchedule {
    timezone: string;
    time_window_start: string;           // "HH:MM"
    time_window_end: string;             // "HH:MM"
    allowed_days: number[];              // 0=Mon … 6=Sun
    sources?: Partial<Record<"timezone" | "time_window_start" | "time_window_end" | "allowed_days", CampaignScheduleSource>>;
    account_rules?: Record<string, unknown>;
    ignore_schedule_requested?: boolean;
    ignore_schedule_allowed?: boolean;
    /** What the dialer does: true only when "call anytime" was asked for AND is allowed. */
    ignore_schedule?: boolean;
    contact_timezones?: Record<string, unknown>;
}

/** What a campaign is doing now (GET /campaigns/{id} only). Null when the server's side read failed. */
export interface CampaignProgress {
    live_calls?: number;
    jobs_awaiting_dispatch?: number;
    /** "preparing" | "stopping" | "pausing", otherwise the stored status. */
    phase?: string | null;
}

export interface CampaignDetailAnswer {
    campaign: Campaign;
    effective_schedule?: CampaignEffectiveSchedule | null;
    progress?: CampaignProgress | null;
}

export interface CampaignCreate extends CampaignVoiceSettingsValue {
    /** 2026-09-09: inbound campaigns are created with the SAME creator; only this differs. Default outbound. */
    direction?: "outbound" | "inbound";
    name: string;
    description?: string;
    // Freeform extra instructions. Backend always keeps this below the
    // production guardrails/persona prompt; it is never the full prompt.
    system_prompt: string;
    voice_id: string;
    goal?: string;

    // Required production prompt path. New/edited campaigns must use one
    // of the backend personas; custom text is only additional instructions.
    persona_type: PersonaType;
    company_name: string;
    agent_names: string[];      // 1..3 names — rotated per call
    // Optional per-name gender ("male"|"female") so each call picks a name
    // matching the selected voice's gender.
    agent_name_genders?: Record<string, string>;
    campaign_slots: Record<string, unknown>;
    campaign_brief?: CampaignBrief;
    // Knowledge-first campaign (vectorless-RAG wizard): content comes from the
    // uploaded knowledge base, so per-persona content slots are not required and
    // the persona prompt is a lean identity+tone shell. Default false.
    knowledge_driven?: boolean;
    // Per-campaign TTS provider (cartesia|google|deepgram|elevenlabs). Omit to
    // use the tenant global. The voice_id is validated against this provider.
    tts_provider?: string;
    // Per-campaign calling hours + timezone (Phase 3c-v2).
    calling_schedule?: CampaignCallingSchedule;
}

/**
 * QA H7 / F3-03: an edit carries the version (`updated_at`, the exact server
 * string) its editor read. The server refuses a stale one with 409
 * `campaign_version_conflict` instead of overwriting a newer save.
 */
export type CampaignUpdate = CampaignCreate & { expected_updated_at?: string };

export function isCampaignVersionConflict(error: unknown): boolean {
    return isApiClientError(error) && error.status === 409 && error.code === "campaign_version_conflict";
}

/**
 * One transfer leg of a call, exactly as `GET /calls/{call_id}` returns it.
 *
 * Every key is optional because the server projects each row straight from
 * nullable `call_legs` columns and serialises the dict verbatim. Nothing here
 * is frontend-invented — the key set is the server's SELECT list.
 *   backend/app/api/v1/endpoints/calls.py:265       — CallDetail.transfer_legs
 *   backend/app/api/v1/endpoints/calls.py:1329-1337 — the selected columns
 */
export interface TransferLeg {
    id?: string | null;
    leg_type?: string | null;
    direction?: string | null;
    provider?: string | null;
    provider_leg_id?: string | null;
    from_number?: string | null;
    to_number?: string | null;
    status?: string | null;
    started_at?: string | null;
    answered_at?: string | null;
    ended_at?: string | null;
    duration_seconds?: number | null;
    metadata?: Record<string, unknown> | null;
}

/**
 * The server's own reason a transfer leg reached its terminal state, or null
 * when it did not supply one. Written into the leg metadata alongside the
 * terminal status — backend/app/domain/services/telephony/inbound_transfer.py:1410-1435
 * (`parent_already_terminal`, the raw adapter status, or `provider_target_absent`).
 * Returns null rather than a placeholder so the caller renders nothing.
 */
export function transferLegTerminalReason(leg: TransferLeg): string | null {
    const value = leg?.metadata?.terminal_reason;
    if (typeof value !== "string") return null;
    const trimmed = value.trim();
    return trimmed ? trimmed : null;
}

/**
 * The message to show when starting a campaign is refused.
 *
 * The out-of-minutes gate answers 402 with a structured detail carrying its
 * own `message`, already naming the allocation and the minutes used, and the
 * http client exposes that object as `.details`:
 *   backend/app/api/v1/endpoints/campaigns.py:657-671
 *
 * That server sentence is preferred over anything written here, because it is
 * the only one that knows the tenant's real numbers. Nothing is computed from
 * the allocation/used/remaining figures the payload also carries — they are
 * the server's to phrase. Falls back to the transport error, then to a plain
 * statement of what failed; never invents a reason.
 */
export function campaignStartErrorMessage(error: unknown): string {
    const detail = (error as { details?: { message?: unknown } } | null)?.details;
    const serverMessage = typeof detail?.message === "string" ? detail.message.trim() : "";
    if (serverMessage) return serverMessage;
    const transportMessage = error instanceof Error ? error.message.trim() : "";
    if (transportMessage) return transportMessage;
    return "Failed to start campaign";
}

// A start refused for an AppSumo license answers 403 with the reason in
// `details.reason` and a general "account on hold" sentence. For these two
// reasons the page shows the license sentence of
// backend/app/domain/services/appsumo/messages.py and a link to Billing.
const DEAL_START_REFUSALS: Record<string, string> = {
    license_revoked: "Calling is paused. A workspace admin can review the license and prepaid minutes in Billing.",
    deal_agents: "This tier has no free agent slots. Pause a running or scheduled campaign first.",
};

/** The message for a refused start, and whether a link to Billing goes under it. */
export function campaignStartRefusal(error: unknown): { message: string; billingLink: boolean } {
    if (isApiClientError(error) && error.status === 403) {
        const reason = (error.details as { reason?: unknown } | null | undefined)?.reason;
        if (typeof reason === "string" && Object.prototype.hasOwnProperty.call(DEAL_START_REFUSALS, reason)) {
            return { message: DEAL_START_REFUSALS[reason]!, billingLink: true };
        }
    }
    return { message: campaignStartErrorMessage(error), billingLink: false };
}

// Call Types
export interface Call {
    id: string;
    campaign_id: string;
    campaign_name?: string;
    lead_id: string;
    phone_number: string;
    status: string;
    outcome?: string;
    duration_seconds?: number;
    transcript?: string;
    created_at: string;
    started_at?: string;
    ended_at?: string;
    /** One-line AI summary headline returned by the call list endpoint. */
    summary?: string;
    /** Recording id (if a recording exists) — enables inline play in the list. */
    recording_id?: string | null;
    /** AI per-call verdict ("qualified | …", "callback | …", "no_interest | …") — the "was this call a success" answer. */
    lead_outcome?: string | null;
    /** The contact's best time to call, as the server sends it on the list. */
    best_time_to_call?: string | null;
    /** Contact the caller GAVE during the call (not the line they rang from). */
    captured_phone?: string | null;
    captured_email?: string | null;
    /** false = the caller said it but never confirmed the read-back. */
    captured_phone_confirmed?: boolean | null;
    captured_email_confirmed?: boolean | null;
    /** True when a reviewer has left a voice note on this call. */
    has_feedback?: boolean;
    /** Direction defaults to outbound for historical rows. */
    direction?: "inbound" | "outbound";
    /** Originating party. Null is valid for privacy-blocked inbound ANI. */
    from_number?: string | null;
    /** Destination party; for inbound calls this is the called public DID. */
    to_number?: string | null;
    /** Inbound caller identity. May be privacy-masked by the server. */
    caller_ani?: string | null;
    /** Public DID that received the inbound call. */
    called_did?: string | null;
    inbound_campaign_id?: string | null;
    assignment_id?: string | null;
    route_id?: string | null;
    route_version?: number | null;
    config_version?: number | null;
    config_checksum?: string | null;
    admission_status?: string | null;
    admission_reason?: string | null;
    consent_status?: string | null;
    processing_status?: string | null;
    billing_status?: string | null;
    billing_hold_reason?: string | null;
    /**
     * Seconds the server actually settled for this call — read straight off
     * the immutable usage ledger, NOT off `duration_seconds`.
     *   backend/app/api/v1/endpoints/calls.py:263 (field)
     *   backend/app/api/v1/endpoints/calls.py:1306-1312 (ledger read)
     *
     * Detail-only: the list endpoint does not project it. Null/absent for
     * every call the server has not settled — an unsettled or held call has
     * no billed quantity, and one must never be inferred from its duration.
     */
    billed_duration_seconds?: number | null;
    recording_status?: string | null;
    recording_notice?: string | null;
    recording_transfer_part?: string | null;
    transcript_status?: string | null;
    media_state?: string | null;
    /**
     * Transfer legs of this call. Detail-only — the list endpoint does not
     * project them. Undefined when the server sent no array at all; an empty
     * array is the ordinary case for a call that was never transferred.
     */
    transfer_legs?: TransferLeg[];
}

/**
 * Body of POST /campaigns/{id}/start. The backend saves `first_speaker` in the
 * campaign's calling_config; the Start dialog opens on that saved value and
 * sends what it shows.
 */
export interface CampaignStartOptions {
    first_speaker: "agent" | "user";
    batch_size?: number;
    call_gap_seconds?: number;
}

export interface CampaignTerminationSummary {
    status: "confirmed" | "partial" | "lookup_failed";
    total_selected: number;
    requested: number;
    attempted: number;
    confirmed: number;
    deferred: number;
    unconfirmed: number;
    missing_identity: number;
    reasons: Record<string, number>;
    lookup_error: string | null;
}

export interface CampaignControlResponse {
    message: string;
    campaign: Campaign & { termination_summary?: CampaignTerminationSummary };
    termination_summary: CampaignTerminationSummary;
}

export interface CallListFilters {
    direction?: "inbound" | "outbound";
    inboundCampaignId?: string;
}

// AI Call Summary Types
export interface CallSummaryObj {
    headline: string;
    outcome: string;
    /** Structured lead qualification extracted after the call; optional on historical summaries. */
    qualification_status?: "qualified" | "nurture" | "unqualified" | "unknown" | string;
    decision_maker_status?: string;
    identified_need?: string;
    timeline?: string;
    budget_information?: string;
    what_happened: string;
    key_points: string[];
    objections: Array<{ objection: string; handled: string }>;
    commitments: string[];
    action_items: Array<{ item: string; owner: string }>;
    sentiment: string;
    next_step: string;
    /** Actionable follow-up suggestions from the post-call AI (timing, what to send, which concern to lead with). */
    follow_up_tips?: string[];
    notable_quotes: string[];
}

export interface CallSummaryEnvelope {
    available: boolean;
    summary: CallSummaryObj | null;
    source_evidence?: {
        transcript_save_state: "complete" | "partial" | "failed" | "unknown";
        summary_current: boolean;
        review_required: boolean;
        revision: string | null;
    };
}

export interface CallDetail extends Call {
    summary?: string;
    recording_id?: string;
}

// Contact Types
export interface Contact {
    id: string;
    campaign_id: string;
    phone_number: string;
    /** Additional mobile value; falls back to phone_number in API responses. */
    mobile_number?: string;
    business_number?: string;
    first_name?: string;
    last_name?: string;
    full_name?: string;
    email?: string;
    company_name?: string;
    job_title?: string;
    best_time_to_call?: string;
    timezone?: string;
    calling_notes?: string;
    preferred_contact_method?: string;
    do_not_call?: boolean;
    custom_fields?: Record<string, unknown>;
    status: string;
    last_call_result: string;
    call_attempts: number;
    created_at: string;
    // Lead qualification fields set by the post-call AI. Optional because they
    // only populate once a call flags this contact as a lead (the contacts
    // endpoint SELECT *s the leads row, so they arrive at runtime).
    is_lead?: boolean;
    follow_up_note?: string | null;
    qualified_at?: string | null;
    qualified_call_id?: string | null;
    latest_analysis_note?: string | null;
    latest_analysis_call_id?: string | null;
    latest_analysis_at?: string | null;
}

export interface ContactMutation {
    phone_number: string;
    mobile_number?: string;
    business_number?: string;
    first_name?: string;
    last_name?: string;
    full_name?: string;
    email?: string;
    company_name?: string;
    job_title?: string;
    best_time_to_call?: string;
    timezone?: string;
    calling_notes?: string;
    preferred_contact_method?: string;
    do_not_call?: boolean;
}

// Contact List Types (grouped uploads / pasted batches).
// A campaign's contacts are grouped into named lists — one per CSV upload or
// paste batch. A synthetic `{id:"ungrouped"}` list is returned by the backend
// whenever NULL-list leads exist; it CANNOT be toggled or called (the UI hides
// those controls for it) and its `created_at` is null.
export interface ContactList {
    id: string;
    name: string;
    /** Where the list came from ("csv", "paste", …). Absent for the synthetic ungrouped list. */
    source?: string | null;
    is_active: boolean;
    contact_count: number;
    created_at: string | null;
    /** Permission to call this list. Absent until the backend sends it: treat as unknown. */
    permission?: ContactListPermission;
    /** Set on the answer to a permission save when the server queued the contacts (absent on an older server). */
    queued_for_calling?: number | null;
    /** The server's own sentence about a permission save (absent on an older server). */
    message?: string | null;
}

/** GET /campaigns/{id}/contact-permission. Absent (404) on an older server. */
export interface ContactPermissionSummary {
    dial_gate: "off" | "warn" | "on";
    statement_version: string;
    waiting_without_permission: number;
    ungrouped_without_permission: number;
    queues_on_confirm: boolean;
    /** Fingerprint of the contacts that are in no list, as the server saw them when it answered. Absent on an older server. */
    ungrouped_token?: string;
}

/** Answer to POST /campaigns/{id}/contact-lists/ungrouped/permission. */
export interface UngroupedPermissionResult {
    list: ContactList;
    contacts_confirmed: number;
    queued_for_calling: number | null;
    message: string;
}

/** Result of POST /contact-lists/{id}/call — placing REAL outbound calls now. */
export interface ContactListCallResult {
    list_id: string;
    is_active: boolean;
    eligible_count: number;
    jobs_enqueued: number;
    started: boolean;
    message: string;
}

// Internal types for backend responses
interface CallListItem {
    id: string;
    talklee_call_id?: string;
    timestamp: string;
    to_number: string;
    from_number?: string | null;
    status: string;
    duration_seconds?: number;
    outcome?: string;
    campaign_name?: string;
    recording_id?: string | null;
    lead_outcome?: string | null;
    best_time_to_call?: string | null;
    captured_phone?: string | null;
    captured_email?: string | null;
    captured_phone_confirmed?: boolean | null;
    captured_email_confirmed?: boolean | null;
    has_feedback?: boolean;
    campaign_id?: string | null;
    direction?: "inbound" | "outbound" | string;
    caller_ani?: string | null;
    called_did?: string | null;
    inbound_campaign_id?: string | null;
    assignment_id?: string | null;
    route_id?: string | null;
    route_version?: number | null;
    config_version?: number | null;
    config_checksum?: string | null;
    admission_status?: string | null;
    admission_reason?: string | null;
    consent_status?: string | null;
    processing_status?: string | null;
    billing_status?: string | null;
    billing_hold_reason?: string | null;
    recording_status?: string | null;
    recording_notice?: string | null;
    recording_transfer_part?: string | null;
    transcript_status?: string | null;
    media_state?: string | null;
}

// Dashboard API - Real backend integration.
//
// AH-Phase-B: shared HttpClient instance (see lib/api.ts → sharedHttpClient).
// One instance, one single-flight refresh state, no parallel
// /auth/refresh races between dashboard-api and api.ts.
class DashboardApi {
    private get client() { return sharedHttpClient(); }

    // Dashboard
    async getDashboardSummary(tz?: string): Promise<DashboardSummary> {
        return this.client.request({
            path: "/dashboard/summary",
            method: "GET",
            params: tz ? { tz } : undefined,
        });
    }

    // Campaigns
    async listCampaigns(): Promise<{ campaigns: Campaign[] }> {
        return this.client.request({
            path: "/campaigns",
            method: "GET",
        });
    }

    async getCampaign(id: string): Promise<CampaignDetailAnswer> {
        return this.client.request({
            path: `/campaigns/${id}`,
            method: "GET",
        });
    }

    async createCampaign(data: CampaignCreate): Promise<{ campaign: Campaign }> {
        const response = await this.client.request<{ campaign: Campaign | null }>({
            path: "/campaigns",
            method: "POST",
            body: data,
        });
        if (!response.campaign?.id) {
            throw new Error("Campaign creation failed. The backend did not return a created campaign.");
        }
        return { campaign: response.campaign };
    }

    async duplicateCampaign(id: string): Promise<{ campaign: Campaign }> {
        const response = await this.client.request<{ campaign: Campaign | null }>({
            path: `/campaigns/${id}/duplicate`,
            method: "POST",
        });
        if (!response?.campaign?.id) {
            throw new Error("Campaign duplication failed. The backend did not return a duplicated campaign.");
        }
        return { campaign: response.campaign };
    }

    async updateCampaign(id: string, data: CampaignUpdate): Promise<{ campaign: Campaign }> {
        const response = await this.client.request<{ campaign: Campaign | null }>({
            path: `/campaigns/${id}`,
            method: "PUT",
            body: data,
        });
        if (!response.campaign?.id) {
            throw new Error("Campaign update failed. The backend did not return an updated campaign.");
        }
        return { campaign: response.campaign };
    }

    /** Apply a TTS provider+voice to a chosen set of campaigns (per-campaign). */
    async applyTtsConfig(input: {
        tts_provider: string;
        tts_voice_id: string;
        campaign_ids: string[];
    }): Promise<{ updated: string[]; count: number }> {
        return this.client.request({
            path: "/campaigns/apply-tts-config",
            method: "POST",
            body: input,
        });
    }

    async previewCampaignPrompt(input: CampaignVoiceSettingsValue & {
        persona_type: "lead_gen" | "customer_support" | "receptionist";
        company_name: string;
        agent_name: string;
        campaign_slots: Record<string, unknown>;
        additional_instructions?: string;
        campaign_brief?: CampaignBrief;
        direction?: "outbound" | "inbound";
        /** Who talks first. Independent of direction. */
        opening_mode?: "agent_first" | "callee_first";
        knowledge_driven?: boolean;
    }): Promise<{
        system_prompt: string;
        greeting: string;
        direction: "outbound" | "inbound";
        opening_mode: "agent_first" | "callee_first";
        has_inbound_directive: boolean;
        prompt_chars: number;
        campaign_guidance_chars: number;
        campaign_guidance_budget_chars: number;
        /** Saving will be refused; the preview shows what a live call would run. */
        over_budget: boolean;
        layers: Array<{ key: string; label: string; content: string }>;
        /** Optional; read with parseOutboundFirstWords (absent, null or malformed all mean none). */
        outbound_first_words?: unknown;
    }> {
        return this.client.request({
            path: "/campaigns/preview-prompt",
            method: "POST",
            body: {
                persona_type: input.persona_type,
                company_name: input.company_name,
                agent_name: input.agent_name,
                campaign_slots: input.campaign_slots,
                additional_instructions: input.additional_instructions,
                campaign_brief: input.campaign_brief,
                direction: input.direction ?? "outbound",
                opening_mode: input.opening_mode,
                knowledge_driven: input.knowledge_driven ?? false,
            },
        });
    }

    // `first_speaker` has no default here: every start carries the choice shown
    // in the shared Start dialog, which opens on the campaign's saved value.
    async startCampaign(
        id: string,
        opts: CampaignStartOptions,
    ): Promise<{ message: string; jobs_enqueued: number; jobs_withheld?: number }> {
        const body: Record<string, unknown> = {
            first_speaker: opts.first_speaker,
        };
        // Only send pacing settings when the caller set them, so omitting one
        // leaves the campaign's existing setting untouched.
        if (opts?.batch_size !== undefined && opts?.batch_size !== null) {
            body.batch_size = opts.batch_size;
        }
        if (opts?.call_gap_seconds !== undefined && opts?.call_gap_seconds !== null) {
            body.call_gap_seconds = opts.call_gap_seconds;
        }
        return this.client.request({
            path: `/campaigns/${id}/start`,
            method: "POST",
            body,
        });
    }

    async getMinutesStatus(): Promise<MinutesStatus> {
        return this.client.request({
            path: `/campaigns/minutes/status`,
            method: "GET",
        });
    }

    async pauseCampaign(id: string): Promise<CampaignControlResponse> {
        return this.client.request({
            path: `/campaigns/${id}/pause`,
            method: "POST",
        });
    }

    async stopCampaign(id: string): Promise<CampaignControlResponse> {
        return this.client.request({
            path: `/campaigns/${id}/stop`,
            method: "POST",
        });
    }

    async deleteCampaign(id: string): Promise<{ message: string }> {
        return this.client.request({
            path: `/campaigns/${id}`,
            method: "DELETE",
        });
    }

    async getCampaignStats(id: string): Promise<{
        campaign_id: string;
        campaign_status: string;
        total_leads: number;
        qualified_leads?: number;
        job_status_counts: Record<string, number>;
        call_outcome_counts: Record<string, number>;
        goals_achieved: number;
        /** Why the dialer is not placing calls right now (null/absent when nothing blocks). */
        blocking_reason?: CampaignBlockingReason | null;
        /** What the campaign is doing, derived server-side from the block reason. */
        activity?: CampaignActivity | null;
    }> {
        return this.client.request({
            path: `/campaigns/${id}/stats`,
            method: "GET",
        });
    }

    // Contacts
    async listContacts(
        campaignId: string,
        page: number = 1,
        pageSize: number = 50,
        opts?: { listId?: string | null; search?: string | null }
    ): Promise<{ items: Contact[]; total: number; page: number; page_size: number }> {
        const params: Record<string, string> = { page: String(page), page_size: String(pageSize) };
        // `list_id` accepts a real list id OR the synthetic "ungrouped" sentinel.
        if (opts?.listId) params.list_id = opts.listId;
        const search = opts?.search?.trim();
        if (search) params.search = search;
        return this.client.request({
            path: `/campaigns/${campaignId}/contacts`,
            method: "GET",
            params,
        });
    }

    // Contact lists (grouped uploads). Fail-soft in the UI: callers show an
    // error strip on reject but never blank the page.
    async listContactLists(campaignId: string): Promise<ContactList[]> {
        return this.client.request({
            path: `/campaigns/${campaignId}/contact-lists`,
            method: "GET",
        });
    }

    /** Toggle a list active/inactive. The synthetic "ungrouped" list rejects this. */
    async updateContactList(listId: string, isActive: boolean): Promise<ContactList> {
        return this.client.request({
            path: `/contact-lists/${listId}`,
            method: "PATCH",
            body: { is_active: isActive },
        });
    }

    /** Places REAL outbound calls to a list's eligible contacts immediately.
     *  Treat like Start Campaign — confirm() before calling. */
    async callContactList(listId: string): Promise<ContactListCallResult> {
        return this.client.request({
            path: `/contact-lists/${listId}/call`,
            method: "POST",
        });
    }

    /** Records the permission-to-call confirmation on a list that has none yet. */
    async recordContactListPermission(listId: string, permission: ContactPermission): Promise<ContactList> {
        return this.client.request({
            path: `/contact-lists/${listId}/permission`,
            method: "POST",
            body: permission,
        });
    }

    /** How many contacts have no permission on record. Any error (an older server answers 404) is "no summary": null, never zero. */
    async getContactPermissionSummary(campaignId: string): Promise<ContactPermissionSummary | null> {
        try {
            const data = await this.client.request<ContactPermissionSummary>({
                path: `/campaigns/${campaignId}/contact-permission`,
                method: "GET",
            });
            return data && typeof data.waiting_without_permission === "number" ? data : null;
        } catch {
            return null;
        }
    }

    /**
     * Records the permission statement for exactly the contacts that belong to no list.
     * `expectedToken` is the fingerprint that came with the page (the summary's
     * `ungrouped_token`): the server refuses when the contacts are no longer the ones
     * the person saw, even if their number is the same. Not sent to an older server.
     */
    async confirmUngroupedPermission(
        campaignId: string,
        permission: ContactPermission,
        expectedCount: number,
        expectedToken?: string,
    ): Promise<UngroupedPermissionResult> {
        return this.client.request({
            path: `/campaigns/${campaignId}/contact-lists/ungrouped/permission`,
            method: "POST",
            body: {
                ...permission,
                expected_count: expectedCount,
                ...(expectedToken ? { expected_token: expectedToken } : {}),
            },
        });
    }

    async addContact(
        campaignId: string,
        data: ContactMutation,
        permission: ContactPermission,
    ): Promise<{ message: string; contact: Contact }> {
        return this.client.request({
            path: `/campaigns/${campaignId}/contacts`,
            method: "POST",
            body: { ...data, permission },
        });
    }

    async deleteContact(
        campaignId: string,
        contactId: string
    ): Promise<{ message: string }> {
        // Soft-deletes the lead (status='deleted') on the backend. Works for
        // contacts added via the Add Contact button OR via CSV import — they
        // are all rows in the same leads table.
        return this.client.request({
            path: `/campaigns/${campaignId}/contacts/${contactId}`,
            method: "DELETE",
        });
    }

    async updateContact(
        campaignId: string,
        contactId: string,
        data: Partial<ContactMutation>
    ): Promise<{ message: string; contact: Contact }> {
        return this.client.request({
            path: `/campaigns/${campaignId}/contacts/${contactId}`,
            method: "PATCH",
            body: data,
        });
    }

    // Calls
    //
    // The two list modes below differ only in how they ask for rows; every row
    // is mapped the same way.
    private async fetchCallList<T extends { items: (CallListItem & { summary?: string })[] }>(
        params: Record<string, string | undefined>,
        signal?: AbortSignal,
    ): Promise<{ calls: Call[]; response: T }> {
        const response = await this.client.request<T>({
            // The server's route is /calls/; without the slash every read costs a
            // redirect and a second CORS preflight.
            path: "/calls/",
            method: "GET",
            signal,
            params,
        });

        // Map backend CallListItem to frontend Call format
        const calls: Call[] = response.items.map(item => ({
            id: item.id,
            campaign_id: item.campaign_id ?? "",
            campaign_name: item.campaign_name,
            lead_id: "",
            phone_number: item.direction === "inbound" ? item.from_number || item.caller_ani || "Private caller" : item.to_number,
            status: item.status,
            outcome: item.outcome,
            duration_seconds: item.duration_seconds,
            created_at: item.timestamp,
            summary: item.summary,
            recording_id: item.recording_id,
            lead_outcome: item.lead_outcome,
            best_time_to_call: item.best_time_to_call ?? null,
            captured_phone: item.captured_phone ?? null,
            captured_email: item.captured_email ?? null,
            captured_phone_confirmed: item.captured_phone_confirmed ?? null,
            captured_email_confirmed: item.captured_email_confirmed ?? null,
            has_feedback: item.has_feedback,
            direction: item.direction === "inbound" ? "inbound" : "outbound",
            from_number: item.from_number ?? item.caller_ani,
            to_number: item.to_number ?? item.called_did,
            caller_ani: item.caller_ani ?? item.from_number,
            called_did: item.called_did ?? item.to_number,
            inbound_campaign_id: item.inbound_campaign_id,
            assignment_id: item.assignment_id,
            route_id: item.route_id,
            route_version: item.route_version,
            config_version: item.config_version,
            config_checksum: item.config_checksum,
            admission_status: item.admission_status,
            admission_reason: item.admission_reason,
            consent_status: item.consent_status,
            processing_status: item.processing_status,
            billing_status: item.billing_status,
            billing_hold_reason: item.billing_hold_reason,
            recording_status: item.recording_status,
            recording_notice: item.recording_notice,
            recording_transfer_part: item.recording_transfer_part,
            transcript_status: item.transcript_status,
            media_state: item.media_state,
        }));

        return { calls, response };
    }

    /** Offset mode: one numbered page and the total (an OFFSET scan plus COUNT(*) on the server). */
    async listCalls(page: number = 1, pageSize: number = 20, filters: CallListFilters = {}, signal?: AbortSignal): Promise<{ calls: Call[]; total: number }> {
        const { calls, response } = await this.fetchCallList<{ items: (CallListItem & { summary?: string })[]; total: number }>({
            page: String(page),
            page_size: String(pageSize),
            direction: filters.direction,
            inbound_campaign_id: filters.inboundCampaignId,
        }, signal);

        return {
            calls,
            total: response.total,
        };
    }

    /**
     * Cursor mode (QA F6-03): newest first, with no OFFSET scan and no total.
     * Pass null for the first page and the previous page's `nextCursor` for
     * each following one; `nextCursor` is null on the last page.
     *   backend/app/api/v1/endpoints/calls.py list_calls
     *   backend/docs/call_history_pagination.md
     * The server binds a cursor to the tenant and the exact filter set and
     * answers 422 otherwise, so a continuation must replay the filters its
     * cursor was issued under, and a changed filter starts a new chain.
     */
    async listCallsCursor(cursor: string | null, pageSize: number = 20, filters: CallListFilters = {}, signal?: AbortSignal): Promise<{ calls: Call[]; nextCursor: string | null }> {
        const { calls, response } = await this.fetchCallList<{ items: (CallListItem & { summary?: string })[]; next_cursor?: string | null }>({
            pagination: "cursor",
            cursor: cursor ?? undefined,
            page_size: String(pageSize),
            direction: filters.direction,
            inbound_campaign_id: filters.inboundCampaignId,
        }, signal);

        return { calls, nextCursor: response.next_cursor ?? null };
    }

    async getCall(id: string): Promise<CallDetail> {
        const response = await this.client.request<CallListItem & {
            id: string;
            talklee_call_id?: string;
            timestamp: string;
            to_number: string;
            status: string;
            duration_seconds?: number;
            outcome?: string;
            transcript?: string;
            recording_id?: string;
            campaign_id?: string;
            lead_id?: string;
            summary?: string;
            billed_duration_seconds?: number | null;
            transfer_legs?: TransferLeg[];
            summary_json?: { outcome?: unknown } | null;
        }>({
            path: `/calls/${id}`,
            method: "GET",
        });
        
        // An answer without the call is a failed read.
        if (!response?.id) throw new Error();
        // Map backend response to frontend format
        return {
            id: response.id,
            campaign_id: response.campaign_id || "",
            lead_id: response.lead_id || "",
            phone_number: response.direction === "inbound" ? response.from_number || response.caller_ani || "Private caller" : response.to_number,
            status: response.status,
            outcome: response.outcome,
            duration_seconds: response.duration_seconds,
            transcript: response.transcript,
            created_at: response.timestamp,
            summary: response.summary,
            recording_id: response.recording_id,
            // The verdict the list shows as lead_outcome lives in summary_json.outcome here.
            lead_outcome: typeof response.summary_json?.outcome === "string" ? response.summary_json.outcome : null,
            direction: response.direction === "inbound" ? "inbound" : "outbound",
            from_number: response.from_number ?? response.caller_ani,
            to_number: response.to_number ?? response.called_did,
            caller_ani: response.caller_ani ?? response.from_number,
            called_did: response.called_did ?? response.to_number,
            inbound_campaign_id: response.inbound_campaign_id,
            assignment_id: response.assignment_id,
            route_id: response.route_id,
            route_version: response.route_version,
            config_version: response.config_version,
            config_checksum: response.config_checksum,
            admission_status: response.admission_status,
            admission_reason: response.admission_reason,
            consent_status: response.consent_status,
            processing_status: response.processing_status,
            billing_status: response.billing_status,
            billing_hold_reason: response.billing_hold_reason,
            // Passed through as sent. A non-number (absent field, older
            // server, explicit null for an unsettled call) becomes undefined
            // so that "the server billed nothing yet" stays distinguishable
            // from a billed zero — neither is ever derived from duration.
            billed_duration_seconds:
                typeof response.billed_duration_seconds === "number"
                    ? response.billed_duration_seconds
                    : undefined,
            // Passed through exactly as sent (no `?? null`): the call page must
            // tell "the server did not say" (older server) from "none given".
            captured_phone: response.captured_phone,
            captured_email: response.captured_email,
            captured_phone_confirmed: response.captured_phone_confirmed,
            captured_email_confirmed: response.captured_email_confirmed,
            recording_status: response.recording_status,
            recording_notice: response.recording_notice,
            recording_transfer_part: response.recording_transfer_part,
            transcript_status: response.transcript_status,
            media_state: response.media_state,
            // Passed through untouched. A non-array (absent field, older
            // server) becomes undefined rather than an invented empty list, so
            // "the server said nothing" stays distinguishable from "no legs".
            transfer_legs: Array.isArray(response.transfer_legs) ? response.transfer_legs : undefined,
        };
    }

    async getCallTranscript(id: string, format: "json" | "text" = "json"): Promise<{
        format: string;
        turns?: Array<{ role: string; content: string; timestamp: string }>;
        transcript?: string;
        metadata?: Record<string, number>;
    }> {
        return this.client.request({
            path: `/calls/${id}/transcript`,
            method: "GET",
            params: { format },
        });
    }

    async getCallSummary(id: string): Promise<CallSummaryEnvelope> {
        return this.client.request<CallSummaryEnvelope>({
            path: `/calls/${id}/summary`,
            method: "GET",
            suppressAuthRedirect: true,
        });
    }
}

export const dashboardApi = new DashboardApi();
