"use client";

import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import { DashboardLayout } from "@/components/layout/dashboard-layout";
import { CallTimestamp } from "@/components/calls/call-timestamp";
import { formatTimestamp } from "@/lib/timestamps";
import { DialAgainButton } from "@/components/calls/dial-again-button";
import { Phone, PhoneOff, PhoneIncoming, PhoneOutgoing, Clock, CalendarClock, ChevronRight, ChevronDown, FileText, Megaphone, Loader2, Sparkles, Play, Pause, Search, Mic, ThumbsUp } from "lucide-react";
import Link from "next/link";
import { motion, AnimatePresence } from "framer-motion";
import { EmptyState, LoadingState, failedReadMessage, failedReadRequestId } from "@/components/states/page-states";
import { useCalls, useCallTranscript, useCallSummary } from "@/lib/api-hooks";
import type { Call } from "@/lib/dashboard-api";
import { CallSummaryCard } from "@/components/calls/CallSummaryCard";
import { CallsLoadError, SummaryPreview, distinctDidOptions, inboundCampaignFilterOptions } from "@/components/calls/call-panels";
import { statusPillClass } from "@/lib/status-colors";
import { humanizeOutcome } from "@/lib/call-outcome-label";
import { extendedApi } from "@/lib/extended-api";
import { CallIssuesBanner } from "@/components/calls/call-issues-banner";
import { CallerGave } from "@/components/calls/caller-gave";
import {
    CallHistoryFormButton,
    CallHistoryNotesField,
    CallReviewModal,
    LeadTypeSelect,
    LeadAccentIcon,
} from "@/components/calls/call-history-workflow-controls";
import { Select } from "@/components/ui/select";
import { CallHistoryDownload, describeCallHistoryFilters } from "@/components/calls/call-history-download";
import { CallHistoryTable } from "@/components/calls/call-history-table";
import { useWhiteLabelBranding } from "@/components/white-label/white-label-branding-provider";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { getRecordingCapabilities } from "@/lib/media-permissions";
import { useEffectivePermissions } from "@/lib/queries/inbound-queries";
import { useAuth } from "@/lib/auth-context";
import { useCallHistoryWorkflow, type CallWorkflowPatch } from "@/lib/use-call-history-workflow";
import {
    defaultCallHistoryWorkflow,
    callHasCapturedContact,
    classifyCall,
    isActiveCallStatus,
    type CallHistoryWorkflowEntry,
    type CallHistoryWorkflowMap,
} from "@/lib/call-history-workflow";

function getStatusIcon(status: string) {
    switch (status) {
        case "answered":
        case "completed":
            return <Phone className="h-4 w-4 text-emerald-600 dark:text-emerald-400" />;
        case "failed":
        case "no_answer":
        case "busy":
            return <PhoneOff className="h-4 w-4 text-red-600 dark:text-red-400" />;
        case "in_progress":
            return <PhoneIncoming className="h-4 w-4 text-blue-600 dark:text-blue-400" />;
        default:
            return <Phone className="h-4 w-4 text-muted-foreground" />;
    }
}

// Column order (2026-09-07): Phone/Duration | Lead type | Outcome | Notes | Time | AI Summary | AI Script/Form | Actions.
// The time column sits right before the AI summary so date, summary and form read left-to-right as one review flow.
// 2026-09-08: the time cell is a clock icon only (details on hover), so its column is icon-width (2.5rem).
// Fixed (non-fr) tracks keep the header and every row pixel-identical so cells never drift out from
// under their heading; only Notes flexes to soak up extra width. Shared verbatim by the header row
// and every `CallRow` grid cell (see `CampaignSection`), both floored at DESKTOP_CALL_MIN_WIDTH, so a
// single `overflow-x-auto` ancestor scrolls them together with no JS involved.
const DESKTOP_CALL_GRID =
    "grid-cols-[10rem_7.5rem_6rem_minmax(5.5rem,1fr)_2.5rem_5.5rem_6.5rem_8.75rem]";
// The Actions track (8.75rem) holds all four 2rem action buttons at full size with their
// three gap-1 (0.25rem) gutters: 4 × 2rem + 3 × 0.25rem = 8.75rem.
// Column tracks (10 + 7.5 + 6 + 5.5 + 2.5 + 5.5 + 6.5 + 8.75 = 52.25rem) + 7 gap-2 gutters (3.5rem)
// + the row's own px-3 inset (1.5rem) = 57.25rem exactly. Applying that as an explicit min-width
// on both the header and every row (rather than relying on the grid's own implicit
// shrink-resistance) is what makes them pixel-identical regardless of a given row's content.
// At 1280px with the sidebar expanded (232px) the card's inner width is ~934px (58.4rem), so
// 57.25rem (916px) renders the full 8-column grid with zero internal scroll — the tightest
// supported desktop case.
const DESKTOP_CALL_MIN_WIDTH = "min-w-[57.25rem]";

// In-card scroll cap for a campaign's row list (CampaignSection): with 10+
// calls, only the first 9 stay fully visible and the rest scroll inside the
// card. Height is the SUM of the first 9 rows' real rendered heights (not
// firstRowHeight × 9) because inbound/outbound rows differ in height.
const CALL_HISTORY_ROWS_VISIBLE = 9;
// Header/row cell indexes of the fixed-width columns right of Notes: time, AI Summary, AI Script / Form, Actions.
const FIXED_TRACK_HEADINGS = [4, 5, 6, 7];
const CALL_HISTORY_ROW_GAP_PX = 8; // matches the rows list's `space-y-2` (0.5rem)

function formatDuration(seconds?: number) {
    if (!seconds) return "--";
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${secs.toString().padStart(2, "0")}`;
}

function DirectionBadge({ direction }: { direction?: "inbound" | "outbound" }) {
    const inbound = direction === "inbound";
    return (
        <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide ${inbound ? "border-blue-500/30 bg-blue-500/10 text-blue-700 dark:text-blue-300" : "border-border bg-muted/40 text-muted-foreground"}`}>
            {inbound ? <PhoneIncoming className="h-3 w-3" aria-hidden /> : <PhoneOutgoing className="h-3 w-3" aria-hidden />}
            {inbound ? "Inbound" : "Outbound"}
        </span>
    );
}

function CallHighlight({ call }: { call: Call }) {
    // The one-line outcome of the call (what the caller wants next), so the
    // list answers "what happened" without opening the summary.
    const text = call.summary?.trim();
    if (!text) return null;
    return (
        <span className="line-clamp-2 text-xs leading-snug text-muted-foreground" title={text}>
            {text}
        </span>
    );
}

function CallParties({ call }: { call: Call }) {
    if (call.direction === "inbound") {
        return <><span className="truncate text-sm font-semibold text-foreground">{call.from_number || "Private caller"}</span><span className="break-words text-xs text-muted-foreground">to {call.to_number || "assigned phone number"}</span><CallHighlight call={call} /></>;
    }
    return <><span className="truncate text-sm font-semibold text-foreground">{call.phone_number}</span><span className="truncate text-xs text-muted-foreground">From {call.from_number || "not recorded"}</span><CallHighlight call={call} /></>;
}

// The per-call "best time to call" the panel shows. The server sends it on the
// list item and the list mapper (dashboard-api.ts) carries it on `Call`.
function callBestTimeToCall(call: Call): string | null {
    const value = call.best_time_to_call;
    return typeof value === "string" && value.trim() ? value.trim() : null;
}

// Read-only members never reach the save path, even by a synthetic change event.
function ignoreWorkflowChange() {}

// Saving lead type, notes, the form and a review needs calls:create on the
// server. The workflow controls have no disabled prop, so a disabled fieldset
// (display: contents, no box) switches off everything inside it.
function EditLock({ canEdit, children }: { canEdit: boolean; children: ReactNode }) {
    return <fieldset disabled={!canEdit} className="contents m-0 min-w-0 border-0 p-0">{children}</fieldset>;
}

function CallRow({
    call,
    timeZone,
    canPlayMedia,
    canEdit,
    workflow,
    onWorkflowChange,
    onReview,
}: {
    call: Call;
    timeZone?: string;
    canPlayMedia: boolean;
    canEdit: boolean;
    workflow: CallHistoryWorkflowEntry;
    onWorkflowChange: (call: Call, patch: CallWorkflowPatch) => void;
    onReview: (call: Call) => void;
}) {
    const [expanded, setExpanded] = useState(false);
    const [summaryPreviewOpen, setSummaryPreviewOpen] = useState(false);
    const [bestTimeOpen, setBestTimeOpen] = useState(false);
    const bestTimeToCall = callBestTimeToCall(call);
    const [showTranscript, setShowTranscript] = useState(false);
    const summaryQuery = useCallSummary(expanded || summaryPreviewOpen ? call.id : undefined);
    const transcriptQuery = useCallTranscript(showTranscript ? call.id : undefined, "json");
    const callLabel = call.phone_number || call.from_number || "call";

    // Inline recording playback (same auth/refresh path as the detail page).
    const audioRef = useRef<HTMLAudioElement | null>(null);
    const audioUrlRef = useRef<string | null>(null);
    const [audioLoading, setAudioLoading] = useState(false);
    const [playError, setPlayError] = useState<string | null>(null);
    const [playing, setPlaying] = useState(false);
    const mountedRef = useRef(true);
    const canPlayMediaRef = useRef(canPlayMedia);

    useEffect(() => {
        canPlayMediaRef.current = canPlayMedia;
    }, [canPlayMedia]);

    useEffect(() => {
        const audio = audioRef.current;
        mountedRef.current = true;
        return () => {
            mountedRef.current = false;
            audio?.pause();
            if (audioUrlRef.current) URL.revokeObjectURL(audioUrlRef.current);
            audioUrlRef.current = null;
        };
    }, []);

    useEffect(() => {
        if (!canPlayMedia && audioUrlRef.current) {
            audioRef.current?.pause();
            if (audioRef.current) audioRef.current.removeAttribute("src");
            URL.revokeObjectURL(audioUrlRef.current);
            audioUrlRef.current = null;
        }
    }, [canPlayMedia]);

    const togglePlay = async () => {
        const el = audioRef.current;
        if (!el || !call.recording_id || !canPlayMedia) return;
        if (playing) { el.pause(); return; }
        setPlayError(null);
        try {
            if (!audioUrlRef.current) {
                setAudioLoading(true);
                const blob = await extendedApi.fetchRecordingPlaybackBlob(call.recording_id);
                const url = URL.createObjectURL(blob);
                if (!mountedRef.current || !canPlayMediaRef.current) {
                    URL.revokeObjectURL(url);
                    return;
                }
                audioUrlRef.current = url;
                el.src = url;
            }
            await el.play();
        } catch {
            // Playback failed (e.g. recording gone): the button goes back to idle and the row says so.
            if (mountedRef.current) setPlayError("Couldn't play this recording.");
        } finally {
            if (mountedRef.current) setAudioLoading(false);
        }
    };

    return (
        <div>
            {/* Stacked card — below 768px. Own full bordered card, all fields
                inline, no grid, no horizontal scroll. */}
            <div className="space-y-3 rounded-xl border border-border bg-background p-4 md:hidden">
                {/* On a narrow phone the lead-type list moves under the number, so the number is shown in full. */}
                <div data-call-card-head className="flex flex-wrap items-start justify-between gap-3">
                    <div className="flex min-w-[11rem] flex-1 items-start gap-2">
                        <LeadAccentIcon leadType={workflow.leadType}>{getStatusIcon(call.status)}</LeadAccentIcon>
                        <div className="flex min-w-0 flex-col gap-1.5">
                            <CallParties call={call} />
                            <div className="flex flex-wrap items-center gap-2">
                                <DirectionBadge direction={call.direction} />
                                <span className="inline-flex items-center gap-1 text-xs text-muted-foreground tabular-nums">
                                    <Clock className="h-3.5 w-3.5" aria-hidden />
                                    {formatDuration(call.duration_seconds)}
                                </span>
                            </div>
                        </div>
                    </div>
                    <EditLock canEdit={canEdit}><LeadTypeSelect
                        value={workflow.leadType}
                        onChange={(leadType) => onWorkflowChange(call, { leadType })}
                        callLabel={callLabel}
                    /></EditLock>
                </div>
                <CallerGave call={call} variant="card" />
                <div className="flex flex-wrap items-center gap-2">
                    {call.outcome ? (
                        <span className={`inline-flex items-center rounded-full px-2 py-1 text-xs font-semibold ${statusPillClass(call.outcome)}`}>
                            {humanizeOutcome(call.outcome)}
                        </span>
                    ) : null}
                    <time dateTime={call.created_at} title={formatTimestamp(call.created_at, timeZone).utc} className="inline-flex items-center gap-1 text-xs text-muted-foreground">
                        <Clock className="h-3.5 w-3.5" aria-hidden />
                        {formatTimestamp(call.created_at, timeZone).label}
                    </time>
                </div>
                <EditLock canEdit={canEdit}><CallHistoryNotesField
                    value={workflow.notes}
                    onChange={(notes) => onWorkflowChange(call, { notes })}
                    callLabel={callLabel}
                /></EditLock>
                <div className="flex flex-wrap items-center gap-2 border-t border-border pt-3">
                    <DialAgainButton call={call} />
                    <TooltipProvider delayDuration={250}>
                        <Tooltip onOpenChange={setSummaryPreviewOpen}>
                            <TooltipTrigger asChild>
                                <button
                                    type="button"
                                    onClick={() => setExpanded((value) => !value)}
                                    aria-expanded={expanded}
                                    className={`inline-flex h-11 items-center gap-1.5 rounded-lg border px-3 text-xs font-medium transition-colors ${expanded ? "border-ring/60 bg-accent text-foreground" : "border-border text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                                >
                                    <Sparkles className="h-4 w-4" aria-hidden />
                                    AI summary
                                </button>
                            </TooltipTrigger>
                            <TooltipContent side="top" align="start" sideOffset={8} className="w-80 max-w-[calc(100vw-2rem)] p-4 shadow-xl">
                                <SummaryPreview fallback={call.summary} isLoading={summaryQuery.isLoading} isError={summaryQuery.isError} requestId={failedReadRequestId(summaryQuery.error)} data={summaryQuery.data} />
                            </TooltipContent>
                        </Tooltip>
                    </TooltipProvider>
                    <button
                        type="button"
                        onClick={() => setShowTranscript((value) => !value)}
                        aria-expanded={showTranscript}
                        className={`inline-flex h-11 items-center gap-1.5 rounded-lg border px-3 text-xs font-medium transition-colors ${showTranscript ? "border-ring/60 bg-accent text-foreground" : "border-border text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                    >
                        <FileText className="h-4 w-4" aria-hidden />
                        Transcript
                    </button>
                    <EditLock canEdit={canEdit}><CallHistoryFormButton
                        value={workflow.form}
                        onChange={(form) => onWorkflowChange(call, { form })}
                        callLabel={callLabel}
                        showLabel
                    /></EditLock>
                    {call.recording_id && canPlayMedia ? (
                        <button type="button" onClick={togglePlay} aria-label={playing ? "Pause recording" : "Play recording"} className="inline-flex h-11 items-center gap-1.5 rounded-lg border border-border px-3 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground">
                            {audioLoading ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : playing ? <Pause className="h-4 w-4" aria-hidden /> : <Play className="h-4 w-4" aria-hidden />}
                            Recording
                        </button>
                    ) : null}
                    <button type="button" onClick={() => onReview(call)} disabled={!canEdit} className="inline-flex disabled:cursor-not-allowed disabled:opacity-50 h-11 items-center gap-1.5 rounded-lg border border-border px-3 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground">
                        <ThumbsUp className="h-4 w-4" aria-hidden />
                        Review
                    </button>
                    <Link href={`/calls/${call.id}`} aria-label={call.has_feedback ? "Agent feedback left — open call" : "Leave agent feedback"} className={`inline-flex h-11 w-11 items-center justify-center rounded-lg border ${call.has_feedback ? "border-primary/50 bg-primary/10 text-primary" : "border-border text-muted-foreground hover:bg-accent hover:text-foreground"}`}><Mic className="h-4 w-4" aria-hidden /></Link>
                    <span className="flex-1" />
                    <Link href={`/calls/${call.id}`} className="inline-flex h-11 items-center gap-1.5 rounded-lg border border-border px-3 text-xs font-semibold text-foreground hover:bg-accent">
                        Details
                        <ChevronRight className="h-4 w-4" aria-hidden />
                    </Link>
                </div>
            </div>

            {/* Grid row — 768px and up. Hidden entirely below 768px so it
                never contributes to layout width there. Carries the same
                fixed grid template and min-width as the header (see
                DESKTOP_CALL_GRID / DESKTOP_CALL_MIN_WIDTH) so a shared
                `overflow-x-auto` ancestor (in CampaignSection) scrolls the
                header and every row together — no per-row scroll container,
                no scroll-sync JS. */}
            {/* pr-14 (not px-3): keeps the Actions column's buttons out of the
                fixed chat launcher's lane at the bottom-right of the viewport
                (Group C, 2026-10). The header carries the same inset. */}
            <div data-call-grid="row" className={`hidden ${DESKTOP_CALL_MIN_WIDTH} md:grid ${DESKTOP_CALL_GRID} items-center gap-2 rounded-xl border border-border bg-background pl-3 pr-14 py-3`}>
                <div className="flex min-w-0 flex-col gap-1.5">
                    <div className="flex min-w-0 items-center gap-2">
                        <LeadAccentIcon leadType={workflow.leadType}>{getStatusIcon(call.status)}</LeadAccentIcon>
                        <div className="flex min-w-0 flex-col"><CallParties call={call} /></div>
                    </div>
                    <div className="flex min-w-0 flex-wrap items-center gap-2 pl-9">
                        <DirectionBadge direction={call.direction} />
                        <span className="inline-flex items-center gap-1 text-xs text-muted-foreground tabular-nums" title="Call duration">
                            <Clock className="h-3.5 w-3.5" aria-hidden />
                            {formatDuration(call.duration_seconds)}
                        </span>
                    </div>
                </div>
                <EditLock canEdit={canEdit}><LeadTypeSelect
                    value={workflow.leadType}
                    onChange={(leadType) => onWorkflowChange(call, { leadType })}
                    callLabel={callLabel}
                /></EditLock>
                <div className="min-w-0">
                    {call.outcome ? (
                        <span className={`inline-flex max-w-full items-center truncate rounded-full px-2 py-1 text-xs font-semibold ${statusPillClass(call.outcome)}`} title={humanizeOutcome(call.outcome)}>
                            {humanizeOutcome(call.outcome)}
                        </span>
                    ) : (
                        <span className="text-sm text-muted-foreground">--</span>
                    )}
                </div>
                <EditLock canEdit={canEdit}><CallHistoryNotesField
                    value={workflow.notes}
                    onChange={(notes) => onWorkflowChange(call, { notes })}
                    callLabel={callLabel}
                /></EditLock>
                <div className="flex justify-center">
                    <CallTimestamp iso={call.created_at} durationSeconds={call.duration_seconds} timeZone={timeZone} />
                </div>
                <div className="flex items-center justify-center gap-1">
                    <TooltipProvider delayDuration={250}>
                        <Tooltip onOpenChange={setSummaryPreviewOpen}>
                            <TooltipTrigger asChild>
                                <button
                                    type="button"
                                    onClick={() => setExpanded((value) => !value)}
                                    aria-expanded={expanded}
                                    aria-label={expanded ? "Hide AI summary" : "Show AI summary"}
                                    className={`inline-flex h-8 w-8 items-center justify-center rounded-lg border transition-colors ${expanded ? "border-ring/60 bg-accent text-accent-foreground" : "border-border bg-background text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                                >
                                    <Sparkles className="h-4 w-4" aria-hidden />
                                </button>
                            </TooltipTrigger>
                            <TooltipContent side="top" align="end" sideOffset={8} className="w-80 max-w-[calc(100vw-2rem)] p-4 shadow-xl">
                                <SummaryPreview fallback={call.summary} isLoading={summaryQuery.isLoading} isError={summaryQuery.isError} requestId={failedReadRequestId(summaryQuery.error)} data={summaryQuery.data} />
                            </TooltipContent>
                        </Tooltip>
                    </TooltipProvider>
                    {/* FX5: offered only for a call that carries the field. */}
                    {bestTimeToCall ? <TooltipProvider delayDuration={250}>
                        <Tooltip>
                            <TooltipTrigger asChild>
                                <button
                                    type="button"
                                    onClick={() => setBestTimeOpen((value) => !value)}
                                    aria-expanded={bestTimeOpen}
                                    aria-label={bestTimeOpen ? "Hide best time to call" : "Show best time to call"}
                                    className={`inline-flex h-8 w-8 items-center justify-center rounded-lg border transition-colors ${bestTimeOpen ? "border-ring/60 bg-accent text-accent-foreground" : "border-border bg-background text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                                >
                                    <CalendarClock className="h-4 w-4" aria-hidden />
                                </button>
                            </TooltipTrigger>
                            <TooltipContent side="top" align="end" sideOffset={8} className="shadow-xl">
                                Best time to call
                            </TooltipContent>
                        </Tooltip>
                    </TooltipProvider> : null}
                </div>
                <div className="flex items-center justify-center gap-1">
                    <button
                        type="button"
                        onClick={() => setShowTranscript((value) => !value)}
                        aria-expanded={showTranscript}
                        aria-label={showTranscript ? "Hide transcript" : "Show transcript"}
                        title={showTranscript ? "Hide transcript" : "Show transcript"}
                        className={`inline-flex h-8 w-8 items-center justify-center rounded-lg border transition-colors ${showTranscript ? "border-ring/60 bg-accent text-accent-foreground" : "border-border bg-background text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                    >
                        <FileText className="h-4 w-4" aria-hidden />
                    </button>
                    <EditLock canEdit={canEdit}><CallHistoryFormButton
                        value={workflow.form}
                        onChange={(form) => onWorkflowChange(call, { form })}
                        callLabel={callLabel}
                    /></EditLock>
                </div>
                <div className="flex flex-wrap items-center justify-end gap-1">
                    <DialAgainButton call={call} compact />
                    {call.recording_id && canPlayMedia ? (
                        <button
                            type="button"
                            onClick={togglePlay}
                            aria-label={playing ? "Pause recording" : "Play recording"}
                            title={playing ? "Pause recording" : "Play recording"}
                            className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-background text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                        >
                            {audioLoading ? <Loader2 className="h-4 w-4 animate-spin" aria-hidden /> : playing ? <Pause className="h-4 w-4" aria-hidden /> : <Play className="h-4 w-4" aria-hidden />}
                        </button>
                    ) : null}
                    <button
                        type="button"
                        onClick={() => onReview(call)}
                        disabled={!canEdit}
                        aria-label={`Review call with ${callLabel}`}
                        title="Review call"
                        className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-background text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                    >
                        <ThumbsUp className="h-4 w-4" aria-hidden />
                    </button>
                    <Link
                        href={`/calls/${call.id}`}
                        aria-label={call.has_feedback ? "Agent feedback left — open call" : "Leave agent feedback"}
                        title={call.has_feedback ? "Agent feedback left" : "Leave agent feedback"}
                        className={`inline-flex h-8 w-8 items-center justify-center rounded-lg border transition-colors ${call.has_feedback ? "border-primary/50 bg-primary/10 text-primary" : "border-border bg-background text-muted-foreground hover:bg-accent hover:text-foreground"}`}
                    >
                        <Mic className="h-4 w-4" aria-hidden />
                    </Link>
                    <Link
                        href={`/calls/${call.id}`}
                        aria-label="Open call details"
                        title="Open call details"
                        className="inline-flex h-8 w-8 items-center justify-center rounded-lg border border-border bg-background text-muted-foreground transition-colors hover:bg-accent hover:text-foreground"
                    >
                        <ChevronRight className="h-4 w-4" aria-hidden />
                    </Link>
                </div>
                <CallerGave call={call} variant="row" />
            </div>
            {playError && <p role="alert" data-testid="call-play-error" className="px-4 pb-2 text-xs text-destructive">{playError}</p>}
            <audio
                ref={audioRef}
                hidden
                onPlay={() => setPlaying(true)}
                onPause={() => setPlaying(false)}
                onEnded={() => setPlaying(false)}
            />

            {/* Expandable panels sit outside the min-width-floored grid row
                above (they're siblings, not descendants of it), so they're
                never part of the horizontally-scrollable region — they
                simply take the visible card's normal width at every
                breakpoint and never need horizontal scrolling to read. */}
            <AnimatePresence initial={false}>
                {expanded && (
                    <motion.div
                        key="summary"
                        initial={{ opacity: 0, height: 0 }}
                        animate={{ opacity: 1, height: "auto" }}
                        exit={{ opacity: 0, height: 0 }}
                        transition={{ duration: 0.18 }}
                        className="mt-2 overflow-hidden rounded-xl border border-border bg-muted/40"
                    >
                        <div className="px-4 py-3">
                            <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                                <Sparkles className="h-3.5 w-3.5" />
                                AI Summary
                            </div>
                            <CallSummaryCard
                                isLoading={summaryQuery.isLoading}
                                isError={summaryQuery.isError}
                                error={summaryQuery.error}
                                data={summaryQuery.data}
                                onRetry={() => void summaryQuery.refetch()}
                            />
                        </div>
                    </motion.div>
                )}
            </AnimatePresence>

            {/* Desktop only: the button that opens this lives in the grid row, which is hidden below 768px. */}
            <AnimatePresence initial={false}>
                {bestTimeOpen && bestTimeToCall && (
                    <motion.div
                        key="best-time"
                        initial={{ opacity: 0, height: 0 }}
                        animate={{ opacity: 1, height: "auto" }}
                        exit={{ opacity: 0, height: 0 }}
                        transition={{ duration: 0.18 }}
                        className="mt-2 hidden overflow-hidden rounded-xl border border-border bg-muted/40 md:block"
                    >
                        <div className="px-4 py-3">
                            <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                                <CalendarClock className="h-3.5 w-3.5" aria-hidden />
                                Best time to call
                            </div>
                            {bestTimeToCall ? (
                                <p className="text-sm font-semibold text-foreground">{bestTimeToCall}</p>
                            ) : (
                                <p className="text-sm text-muted-foreground">Best time to call is not available for this call yet.</p>
                            )}
                        </div>
                    </motion.div>
                )}
            </AnimatePresence>

            <AnimatePresence initial={false}>
                {showTranscript && (
                    <motion.div
                        key="transcript"
                        initial={{ opacity: 0, height: 0 }}
                        animate={{ opacity: 1, height: "auto" }}
                        exit={{ opacity: 0, height: 0 }}
                        transition={{ duration: 0.18 }}
                        className="mt-2 overflow-hidden rounded-xl border border-border bg-muted/40"
                    >
                        <div className="px-4 py-3">
                            <div className="mb-2 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-muted-foreground">
                                <FileText className="h-3.5 w-3.5" />
                                Transcript
                            </div>
                            {transcriptQuery.isLoading ? (
                                <LoadingState title="Loading transcript…" />
                            ) : transcriptQuery.isError ? (
                                <CallsLoadError
                                    message={failedReadMessage(transcriptQuery.error, "Failed to load transcript.")}
                                    requestId={failedReadRequestId(transcriptQuery.error)}
                                    onRetry={() => void transcriptQuery.refetch()}
                                />
                            ) : transcriptQuery.data?.turns && transcriptQuery.data.turns.length > 0 ? (
                                <div className="max-h-72 space-y-2 overflow-y-auto pr-1">
                                    {transcriptQuery.data.turns.map((turn, i) => {
                                        const isAgent = turn.role === "assistant" || turn.role === "agent";
                                        return (
                                            <div key={i} className="flex gap-2">
                                                <span className={`shrink-0 rounded-md border px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide ${isAgent
                                                    ? "border-cyan-500/40 bg-cyan-500/10 text-cyan-700 dark:text-cyan-300"
                                                    : "border-amber-500/40 bg-amber-500/10 text-amber-700 dark:text-amber-300"
                                                    }`}>
                                                    {isAgent ? "Agent" : "Caller"}
                                                </span>
                                                <p className="text-sm text-foreground leading-relaxed">{turn.content}</p>
                                            </div>
                                        );
                                    })}
                                </div>
                            ) : transcriptQuery.data?.transcript ? (
                                <pre className="max-h-72 overflow-auto whitespace-pre-wrap text-sm text-foreground">{transcriptQuery.data.transcript}</pre>
                            ) : (
                                <p className="text-sm text-muted-foreground">No transcript available for this call.</p>
                            )}
                        </div>
                    </motion.div>
                )}
            </AnimatePresence>
        </div>
    );
}

type CampaignGroup = {
    id: string;
    name: string;
    calls: Call[];
    completed: number;
    failed: number;
    totalDuration: number;
    latest: number; // ms
};

function groupByCampaign(calls: Call[]): CampaignGroup[] {
    const map = new Map<string, CampaignGroup>();
    for (const c of calls) {
        const id = c.campaign_id || c.inbound_campaign_id || "__none__";
        const name = c.campaign_name || (c.direction === "inbound" ? "Inbound calls" : "No campaign");
        let g = map.get(id);
        if (!g) {
            g = { id, name, calls: [], completed: 0, failed: 0, totalDuration: 0, latest: 0 };
            map.set(id, g);
        }
        g.calls.push(c);
        const classification = classifyCall(c);
        if (classification.answered) g.completed++;
        if (classification.failed) g.failed++;
        if (c.duration_seconds) g.totalDuration += c.duration_seconds;
        const ts = new Date(c.created_at).getTime();
        if (Number.isFinite(ts) && ts > g.latest) g.latest = ts;
    }
    for (const g of map.values()) {
        g.calls.sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime());
    }
    return Array.from(map.values()).sort((a, b) => b.latest - a.latest);
}

function CampaignSection({
    group,
    timeZone,
    defaultOpen,
    canPlayMedia,
    canEdit,
    workflow,
    onWorkflowChange,
    onReview,
}: {
    group: CampaignGroup;
    timeZone?: string;
    defaultOpen: boolean;
    canPlayMedia: boolean;
    canEdit: boolean;
    workflow: CallHistoryWorkflowMap;
    onWorkflowChange: (call: Call, patch: CallWorkflowPatch) => void;
    onReview: (call: Call) => void;
}) {
    const [open, setOpen] = useState(defaultOpen);

    // Measure the first 9 rows' real rendered heights (inbound/outbound rows
    // differ in height, so firstRowHeight × 9 would risk a half-cut row) and
    // cap the rows list to that sum once there are 10+ calls in this card.
    const rowRefs = useRef<(HTMLDivElement | null)[]>([]);
    const scrollRef = useRef<HTMLDivElement | null>(null);
    const [rowsMaxHeightPx, setRowsMaxHeightPx] = useState<number | null>(null);
    const callsFingerprint = useMemo(() => group.calls.map((call) => call.id).join(","), [group.calls]);

    useEffect(() => {
        // Below 10 calls no cap applies (rowsScrollCapped below already
        // gates on group.calls.length), so there's nothing to measure — skip
        // without a synchronous setState here (a stale rowsMaxHeightPx value
        // is harmless since rowsScrollCapped's length check ignores it).
        if (group.calls.length < 10) return;
        const measure = () => {
            const visibleCount = Math.min(CALL_HISTORY_ROWS_VISIBLE, group.calls.length);
            let sum = 0;
            for (let i = 0; i < visibleCount; i += 1) {
                const h = rowRefs.current[i]?.getBoundingClientRect().height;
                if (!h || !Number.isFinite(h) || h <= 0) {
                    // A row couldn't be measured — fall back to no cap rather
                    // than clamp to a broken height.
                    setRowsMaxHeightPx(null);
                    return;
                }
                sum += h;
            }
            setRowsMaxHeightPx(Math.round(sum + CALL_HISTORY_ROW_GAP_PX * (visibleCount - 1)));
        };
        const raf = window.requestAnimationFrame(measure);
        window.addEventListener("resize", measure, { passive: true });
        return () => {
            window.cancelAnimationFrame(raf);
            window.removeEventListener("resize", measure);
        };
    }, [group.calls.length, callsFingerprint, open]);

    // Reset scroll to the top when this card's own calls change underneath it
    // (filter, search, direction, DID, campaign, or page) so a stale scroll
    // offset never shows the wrong slice of the new list.
    useEffect(() => {
        if (scrollRef.current) scrollRef.current.scrollTop = 0;
    }, [callsFingerprint]);

    const rowsScrollCapped = group.calls.length >= 10 && rowsMaxHeightPx !== null;

    // Keep the headings of the fixed-width columns right of Notes (time, AI
    // Summary, AI Script / Form, Actions) over their own columns. The header
    // spans the full card width, but the rows list is narrower by its own
    // border (1px) and, once capped, by its vertical scrollbar + `pr-1`, so
    // those columns sit left of their headings by that amount. Each heading is
    // nudged by the measured offset to the first row's matching cell (a
    // transform, so no layout, width or gap changes); it is exact for any
    // scrollbar width (classic, overlay, none). Phone .. Notes start at the
    // left edge, where the offset is only the 1px border, so they are left as is.
    const headerRef = useRef<HTMLDivElement | null>(null);
    useEffect(() => {
        if (!open) return;
        const align = () => {
            const header = headerRef.current;
            const row = scrollRef.current?.querySelector<HTMLElement>('[data-call-grid="row"]');
            if (!header) return;
            for (const index of FIXED_TRACK_HEADINGS) {
                const head = header.children[index] as HTMLElement | undefined;
                if (head) head.style.transform = "";
            }
            if (!row) return;
            for (const index of FIXED_TRACK_HEADINGS) {
                const head = header.children[index] as HTMLElement | undefined;
                const cell = row.children[index] as HTMLElement | undefined;
                if (!head || !cell) continue;
                const h = head.getBoundingClientRect();
                const c = cell.getBoundingClientRect();
                if (h.width === 0 || c.width === 0) continue; // grid hidden below 768px
                const dx = c.left + c.width / 2 - (h.left + h.width / 2);
                if (Math.abs(dx) >= 0.25) head.style.transform = `translateX(${dx.toFixed(2)}px)`;
            }
        };
        align();
        const observer = new ResizeObserver(align);
        if (scrollRef.current) observer.observe(scrollRef.current);
        window.addEventListener("resize", align, { passive: true });
        return () => {
            observer.disconnect();
            window.removeEventListener("resize", align);
        };
    }, [open, callsFingerprint, rowsScrollCapped]);

    return (
        <motion.section
            initial={{ opacity: 0, y: 12 }}
            animate={{ opacity: 1, y: 0 }}
            className="content-card call-history-card overflow-hidden"
        >
            <button
                type="button"
                onClick={() => setOpen((v) => !v)}
                aria-expanded={open}
                className="flex w-full flex-col items-stretch gap-3 text-left sm:flex-row sm:items-center sm:justify-between"
            >
                <div className="flex min-w-0 items-center gap-3">
                    <div className="flex h-9 w-9 shrink-0 items-center justify-center rounded-xl border border-border bg-muted/60">
                        <Megaphone className="h-4 w-4 text-muted-foreground" />
                    </div>
                    <div className="min-w-0">
                        <h3 className="truncate text-sm font-semibold text-foreground">{group.name}</h3>
                        <p className="text-xs text-muted-foreground tabular-nums">
                            {group.calls.length} call{group.calls.length === 1 ? "" : "s"} · {formatDuration(group.totalDuration)} total
                        </p>
                    </div>
                </div>
                <div className="flex shrink-0 flex-wrap items-center gap-2 sm:justify-end">
                    <span className="rounded-full border border-emerald-500/30 bg-emerald-500/10 px-2 py-0.5 text-xs font-semibold text-emerald-700 dark:text-emerald-300 tabular-nums">
                        {group.completed} answered
                    </span>
                    <span className="rounded-full border border-red-500/30 bg-red-500/10 px-2 py-0.5 text-xs font-semibold text-red-700 dark:text-red-300 tabular-nums">
                        {group.failed} failed
                    </span>
                    <ChevronDown className={`h-4 w-4 text-muted-foreground transition-transform ${open ? "rotate-0" : "-rotate-90"}`} />
                </div>
            </button>

            <AnimatePresence initial={false}>
                {open && (
                    <motion.div
                        key="rows"
                        initial={{ opacity: 0, height: 0 }}
                        animate={{ opacity: 1, height: "auto" }}
                        exit={{ opacity: 0, height: 0 }}
                        transition={{ duration: 0.2 }}
                        className="overflow-hidden"
                    >
                        {/* ONE shared overflow-x-auto: the header and every row's grid
                            (see CallRow) live in here together, so a single scrollbar
                            (when the floored min-width doesn't fit) moves both at once.
                            No per-row scroll containers, no scroll-sync JS — the header
                            and each row just render the same grid template at the same
                            min-width. Below 768px both grids are `hidden`, so nothing
                            here overflows and no scrollbar appears; CallRow renders its
                            stacked card instead. The header stays a sibling of the rows
                            list below (not nested inside it), so it never enters the
                            rows list's own vertical scroll and needs no `position:
                            sticky` to stay visible — it only ever scrolls horizontally,
                            together with the rows, via this shared ancestor. */}
                        {/* mr-5: ends the scroll viewport left of the fixed chat
                            launcher's lane, so no cell is ever tappable under the
                            launcher at any horizontal scroll position (Group C). */}
                        <div className="mt-4 mr-5 overflow-x-auto">
                            <div ref={headerRef} data-call-grid="header" className={`hidden ${DESKTOP_CALL_MIN_WIDTH} md:grid ${DESKTOP_CALL_GRID} gap-2 pl-3 pr-14 pb-2 text-left text-xs font-semibold uppercase tracking-wider text-muted-foreground whitespace-nowrap`}>
                                <div>Phone <span className="text-[10px] font-medium normal-case tracking-normal">/ Duration</span></div>
                                <div>Lead type</div>
                                <div>Outcome</div>
                                <div>Notes</div>
                                <div className="flex justify-center" title="Date and time (hover a row's clock)">
                                    <Clock className="h-4 w-4" role="img" aria-label="Date and time" />
                                </div>
                                <div className="text-center">AI Summary</div>
                                <div className="text-center">Transcript <span className="text-[10px] font-medium normal-case tracking-normal">/ Form</span></div>
                                <div className="text-center">Actions</div>
                            </div>
                            <div
                                ref={scrollRef}
                                data-call-grid="rows-scroll"
                                className={`relative space-y-2 md:mt-0 ${rowsScrollCapped ? "overflow-y-auto overscroll-contain pr-1" : ""}`}
                                style={rowsScrollCapped ? { maxHeight: rowsMaxHeightPx ?? undefined } : undefined}
                            >
                                {group.calls.map((call, index) => (
                                    <div
                                        key={call.id}
                                        data-call-row={call.id}
                                        ref={index < CALL_HISTORY_ROWS_VISIBLE ? (el: HTMLDivElement | null) => { rowRefs.current[index] = el; } : undefined}
                                    >
                                        <CallRow
                                            call={call}
                                            timeZone={timeZone}
                                            canPlayMedia={canPlayMedia}
                                            canEdit={canEdit}
                                            workflow={workflow[call.id] ?? defaultCallHistoryWorkflow(call)}
                                            onWorkflowChange={onWorkflowChange}
                                            onReview={onReview}
                                        />
                                    </div>
                                ))}
                            </div>
                        </div>
                    </motion.div>
                )}
            </AnimatePresence>
        </motion.section>
    );
}

export default function CallsPage() {
    const { user } = useAuth();
    const permissions = useEffectivePermissions();
    const recordingCapabilities = getRecordingCapabilities(
        permissions.isSuccess ? permissions.data.permissions : undefined,
    );
    const canPlayMedia = permissions.isSuccess && recordingCapabilities.canRead;
    // The server saves lead type, notes, the form and reviews only with calls:create.
    const effective = permissions.isSuccess ? permissions.data.permissions.map((permission) => permission.trim().toLowerCase()) : [];
    const canEdit = effective.includes("calls:create") || effective.includes("platform:admin");
    // Call history is read with the server's cursor, not offsets (QA F6-03),
    // one cursor page after another until every call is loaded (useCalls),
    // so the search and the filters below cover all calls. The list then shows
    // 50 rows of the filtered result per page.
    const [page, setPage] = useState(1);
    const pageSize = 50;
    const [search, setSearch] = useState("");
    const [filter, setFilter] = useState<"all" | "leads" | "issues">("all");
    const [direction, setDirection] = useState<"all" | "inbound" | "outbound">("all");
    const [inboundCampaignId, setInboundCampaignId] = useState<string | undefined>();
    const [reviewCall, setReviewCall] = useState<Call | null>(null);
    const previousStatusesRef = useRef<Map<string, string> | null>(null);
    const [selectedDid, setSelectedDid] = useState<string | undefined>();
    const [view, setView] = useState<"list" | "table">("list");
    const whiteLabel = useWhiteLabelBranding();

    // The page and every filter live in the address, so a reload or a shared
    // link shows the same view. Read once after mount, written on each change.
    const [addressRead, setAddressRead] = useState(false);

    useEffect(() => {
        const timer = window.setTimeout(() => {
            const params = new URLSearchParams(window.location.search);
            const requestedDirection = params.get("direction");
            if (requestedDirection === "inbound" || requestedDirection === "outbound") setDirection(requestedDirection);
            setInboundCampaignId(params.get("inbound_campaign_id") || undefined);
            const requestedFilter = params.get("filter");
            if (requestedFilter === "leads" || requestedFilter === "issues") setFilter(requestedFilter);
            setSearch(params.get("search") ?? "");
            setSelectedDid(params.get("did") || undefined);
            if (params.get("view") === "table") setView("table");
            const requestedPage = Number(params.get("page"));
            if (Number.isInteger(requestedPage) && requestedPage > 1) setPage(requestedPage);
            setAddressRead(true);
        }, 0);
        return () => window.clearTimeout(timer);
    }, []);

    useEffect(() => {
        if (!addressRead) return;
        const params = new URLSearchParams(window.location.search);
        const put = (key: string, value: string | undefined) => {
            if (value) params.set(key, value);
            else params.delete(key);
        };
        put("page", page > 1 ? String(page) : undefined);
        put("search", search.trim() ? search : undefined);
        put("filter", filter === "all" ? undefined : filter);
        put("direction", direction === "all" ? undefined : direction);
        put("inbound_campaign_id", inboundCampaignId);
        put("did", selectedDid);
        put("view", view === "table" ? "table" : undefined);
        const query = params.toString();
        const next = `${window.location.pathname}${query ? `?${query}` : ""}${window.location.hash}`;
        if (next !== `${window.location.pathname}${window.location.search}${window.location.hash}`) {
            window.history.replaceState(window.history.state, "", next);
        }
    }, [addressRead, page, search, filter, direction, inboundCampaignId, selectedDid, view]);

    const firstPage = () => setPage(1);
    // Direction and inbound campaign are the server's own filters: they are
    // sent with every cursor request, and a change (like a different signed-in
    // tenant) starts a new cursor chain from the first page.
    const q = useCalls(user?.tenant_id ?? null, pageSize, { direction: direction === "all" ? undefined : direction, inboundCampaignId });
    const allCalls = useMemo(() => q.data?.calls ?? [], [q.data]);
    // Search, Leads / Issues and the number filter are applied here, so they
    // read every page again; the server filters above do that by themselves.
    const readAllCallsAgain = () => { void q.refetch(); };

    useEffect(() => {
        const current = new Map(allCalls.map((call) => [call.id, call.status]));
        const previous = previousStatusesRef.current;
        previousStatusesRef.current = current;
        if (!previous) return;

        const justEnded = allCalls.find((call) => {
            const oldStatus = previous.get(call.id);
            return oldStatus && isActiveCallStatus(oldStatus) && !isActiveCallStatus(call.status);
        });
        // Only someone who can save a review is asked for one.
        if (justEnded && canEdit) {
            setReviewCall((currentReview) => currentReview ?? justEnded);
        }
    }, [allCalls, canEdit]);

    // The number filter is about the number that was called: inbound calls
    // only, read from `to_number` ("for inbound calls this is the called
    // public DID", lib/dashboard-api.ts). An outbound destination is never a DID.
    const didOptions = useMemo(() => distinctDidOptions(allCalls.filter((call) => call.direction === "inbound")), [allCalls]);
    const campaignOptions = useMemo(() => inboundCampaignFilterOptions(allCalls), [allCalls]);
    const calls = useMemo(() => {
        const term = search.trim().toLowerCase();
        return allCalls.filter((c) => {
            if (direction !== "all" && c.direction !== direction) return false;
            if (inboundCampaignId && c.inbound_campaign_id !== inboundCampaignId) return false;
            if (selectedDid && !(c.direction === "inbound" && c.to_number === selectedDid)) return false;
            if (term && ![c.phone_number, c.from_number, c.to_number, c.campaign_name, c.captured_phone, c.captured_email].some((entry) => (entry || "").toLowerCase().includes(term))) return false;
            const v = (c.lead_outcome || "").toLowerCase();
            if (filter === "leads") return callHasCapturedContact(c) || v.startsWith("qualified") || v.startsWith("callback");
            if (filter === "issues") {
                return classifyCall(c).failed || v.startsWith("no_interest") || v.startsWith("disqualified");
            }
            return true;
        });
    }, [allCalls, search, filter, direction, inboundCampaignId, selectedDid]);
    // Every filter above runs over all of the loaded calls, so the pages and
    // the footer count the rows that match.
    const total = calls.length;
    const totalPages = Math.max(1, Math.ceil(total / pageSize));
    const currentPage = Math.min(page, totalPages);
    const pageCalls = useMemo(
        () => calls.slice((currentPage - 1) * pageSize, currentPage * pageSize),
        [calls, currentPage],
    );
    // Saved notes and labels are read for the rows on screen only.
    const workflowSync = useCallHistoryWorkflow(pageCalls, user?.tenant_id, user?.id);
    const { workflow, update: updateWorkflow } = workflowSync;
    const error = q.isError ? failedReadMessage(q.error, "Failed to load calls") : "";
    const groups = useMemo(() => groupByCampaign(pageCalls), [pageCalls]);
    const hasActiveFilters = Boolean(search.trim()) || filter !== "all" || direction !== "all" || Boolean(inboundCampaignId) || Boolean(selectedDid);

    return (
        <DashboardLayout title="Call History" description="Review calls, classify leads, capture notes, and complete follow-up forms">
            <CallIssuesBanner />
            {workflowSync.failed ? (
                <div role="alert" className="mb-4 rounded-lg border border-border p-3 text-sm">
                    Call details are not saved or could not load. Retry to sync your pending changes.
                    <button type="button" className="ml-2 font-semibold underline" onClick={workflowSync.retry}>Retry sync</button>
                </div>
            ) : workflowSync.busy ? <p role="status" className="mb-2 text-sm text-muted-foreground">Syncing call details…</p> : null}
            {workflowSync.backupUnavailable ? (
                <p role="alert" className="mb-4 text-sm">Browser backup is unavailable. Keep this page open until your changes save.</p>
            ) : null}
            {q.isLoading ? (
                <LoadingState title="Loading call history" />
            ) : error ? (
                <CallsLoadError message={error} requestId={failedReadRequestId(q.error)} onRetry={() => void q.refetch()} />
            ) : allCalls.length === 0 && !hasActiveFilters ? (
                <EmptyState title="No calls yet" message="Calls will appear here after an outbound campaign starts or an active inbound line receives a call." />
            ) : (
                <div className="space-y-4">
                    {/* Search + filter toolbar — client-side over every loaded call */}
                    <div className="flex flex-col gap-3 lg:flex-row lg:items-center lg:justify-between">
                        <div className="relative w-full sm:max-w-xs">
                            <Search className="pointer-events-none absolute left-3 top-1/2 h-4 w-4 -translate-y-1/2 text-muted-foreground" />
                            <label htmlFor="call-history-search" className="sr-only">Search calls by phone number or campaign</label>
                            <input
                                id="call-history-search"
                                type="text"
                                value={search}
                                onChange={(e) => { setSearch(e.target.value); firstPage(); }}
                                placeholder="Search by phone number or campaign…"
                                className="w-full rounded-lg border border-border bg-background py-2 pl-9 pr-3 text-sm text-foreground placeholder:text-muted-foreground focus:outline-none focus:ring-2 focus:ring-ring/40"
                            />
                        </div>
                        <div className="flex max-w-full flex-wrap items-center gap-2">
                        <div className="flex items-center gap-1 rounded-lg border border-border bg-background p-1" role="group" aria-label="Filter calls by direction">
                            {(["all", "inbound", "outbound"] as const).map((key) => <button key={key} type="button" aria-pressed={direction === key} onClick={() => { setDirection(key); firstPage(); }} className={`rounded-md px-3 py-1 text-xs font-semibold capitalize transition-colors ${direction === key ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground"}`}>{key}</button>)}
                        </div>
                        <div className="flex items-center gap-1 rounded-lg border border-border bg-background p-1" role="group" aria-label="Filter calls by outcome">
                            {([
                                ["all", "All"],
                                ["leads", "Leads"],
                                ["issues", "Issues"],
                            ] as const).map(([key, label]) => (
                                <button
                                    key={key}
                                    type="button"
                                    aria-pressed={filter === key}
                                    onClick={() => { setFilter(key); firstPage(); readAllCallsAgain(); }}
                                    className={`rounded-md px-3 py-1 text-xs font-semibold transition-colors duration-150 ease-out ${
                                        filter === key
                                            ? "bg-accent text-accent-foreground"
                                            : "text-muted-foreground hover:text-foreground"
                                    }`}
                                >
                                    {label}
                                </button>
                            ))}
                        </div>
                        <label htmlFor="call-history-did-filter" className="sr-only">Filter calls by phone number</label>
                        <Select
                            id="call-history-did-filter"
                            ariaLabel="Filter calls by phone number"
                            fitLongestOption
                            value={selectedDid ?? ""}
                            onChange={(next) => { setSelectedDid(next || undefined); firstPage(); readAllCallsAgain(); }}
                            selectClassName="h-auto rounded-lg px-3 py-2 pr-9 text-xs font-semibold"
                        >
                            <option value="">All phone numbers</option>
                            {didOptions.map((did) => <option key={did} value={did}>{did}</option>)}
                        </Select>
                        <label htmlFor="call-history-campaign-filter" className="sr-only">Filter calls by inbound campaign</label>
                        <Select
                            id="call-history-campaign-filter"
                            ariaLabel="Filter calls by inbound campaign"
                            fitLongestOption
                            value={inboundCampaignId ?? ""}
                            onChange={(next) => { setInboundCampaignId(next || undefined); firstPage(); }}
                            selectClassName="h-auto rounded-lg px-3 py-2 pr-9 text-xs font-semibold"
                        >
                            <option value="">All campaigns</option>
                            {campaignOptions.map((campaign) => <option key={campaign.id} value={campaign.id}>{campaign.name}</option>)}
                        </Select>
                        <div className="flex items-center gap-1 rounded-lg border border-border bg-background p-1" role="group" aria-label="Choose how calls are shown">
                            {(["list", "table"] as const).map((key) => <button key={key} type="button" aria-pressed={view === key} onClick={() => setView(key)} className={`rounded-md px-3 py-1 text-xs font-semibold capitalize transition-colors ${view === key ? "bg-primary text-primary-foreground" : "text-muted-foreground hover:text-foreground"}`}>{key === "list" ? "List" : "Table"}</button>)}
                        </div>
                        <CallHistoryDownload
                            calls={calls}
                            complete={q.data?.complete === true}
                            limited={q.data?.limited === true}
                            loadedCount={allCalls.length}
                            knownWorkflow={workflow}
                            filters={describeCallHistoryFilters({ direction, filter, search, did: selectedDid, campaignName: inboundCampaignId ? campaignOptions.find((option) => option.id === inboundCampaignId)?.name ?? inboundCampaignId : undefined })}
                            timeZone={user?.account_timezone}
                            accountName={user?.business_name}
                            brand={{ name: whiteLabel?.branding.displayName ?? "Talk-Lee", logoSrc: whiteLabel?.branding.logo.src ?? "/favicon.svg" }}
                        />
                        </div>
                    </div>

                    {calls.length === 0 ? (
                        <EmptyState
                            title="No calls match your search or filter."
                            actionLabel="Clear filters"
                            onAction={() => {
                                setSearch("");
                                setFilter("all");
                                setDirection("all");
                                setInboundCampaignId(undefined);
                                setSelectedDid(undefined);
                                firstPage();
                                // A cleared server filter starts its own reading.
                                if (direction === "all" && !inboundCampaignId) readAllCallsAgain();
                            }}
                        />
                    ) : view === "table" ? (
                        <CallHistoryTable
                            calls={pageCalls}
                            workflow={workflow}
                            timeZone={user?.account_timezone}
                            canEdit={canEdit}
                            onWorkflowChange={updateWorkflow}
                            onContactCorrected={() => void q.refetch()}
                        />
                    ) : (
                        groups.map((g, idx) => (
                            <CampaignSection
                                key={g.id}
                                group={g}
                                timeZone={user?.account_timezone}
                                defaultOpen={idx === 0}
                                canPlayMedia={canPlayMedia}
                                canEdit={canEdit}
                                workflow={workflow}
                                onWorkflowChange={canEdit ? updateWorkflow : ignoreWorkflowChange}
                                onReview={setReviewCall}
                            />
                        ))
                    )}

                    {calls.length > 0 && (
                        <motion.div
                            initial={{ opacity: 0 }}
                            animate={{ opacity: 1 }}
                            transition={{ delay: 0.3 }}
                            className="flex flex-col gap-3 sm:flex-row sm:items-center sm:justify-between"
                        >
                            {/* The server sends no total in cursor mode: "of N" is the count of the
                                rows loaded, shown only once every page has been read, so it is exact. */}
                            {totalPages > 1 ? (
                                <p className="text-sm text-muted-foreground">
                                    Showing {(currentPage - 1) * pageSize + 1} to {Math.min(currentPage * pageSize, total)}{q.data?.complete ? ` of ${total}` : ""} calls
                                </p>
                            ) : null}
                            <div className="flex gap-2 sm:ml-auto">
                                <button
                                    onClick={() => setPage(Math.max(1, currentPage - 1))}
                                    disabled={currentPage === 1}
                                    className="rounded-lg border border-border bg-background px-3 py-1.5 text-sm font-semibold text-foreground transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground disabled:cursor-not-allowed disabled:opacity-50"
                                >
                                    Previous
                                </button>
                                <button
                                    onClick={() => setPage(Math.min(totalPages, currentPage + 1))}
                                    disabled={currentPage >= totalPages}
                                    className="rounded-lg border border-border bg-background px-3 py-1.5 text-sm font-semibold text-foreground transition-colors duration-150 ease-out hover:bg-accent hover:text-accent-foreground disabled:cursor-not-allowed disabled:opacity-50"
                                >
                                    Next
                                </button>
                            </div>
                        </motion.div>
                    )}
                </div>
            )}
            <CallReviewModal
                key={reviewCall?.id ?? "closed-review"}
                call={reviewCall}
                onClose={() => setReviewCall(null)}
            />
        </DashboardLayout>
    );
}
