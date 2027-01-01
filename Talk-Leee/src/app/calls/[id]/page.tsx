"use client";

import { formatTimestamp } from "@/lib/timestamps";

import { useMemo, useState, useRef, useCallback, useEffect } from "react";
import { useParams, useRouter } from "next/navigation";
import { DashboardLayout } from "@/components/layout/dashboard-layout";
import { Button } from "@/components/ui/button";
import { PrintButton } from "@/components/ui/print-support";
import { ArrowLeft, PhoneIncoming, PhoneOutgoing, Clock, FileText, Play, Download, Pause, Loader2 } from "lucide-react";
import { motion } from "framer-motion";
import { LoadingState, failedReadMessage, failedReadRequestId } from "@/components/states/page-states";
import { useCall, useCallTranscript } from "@/lib/api-hooks";
import { useAuth } from "@/lib/auth-context";
import { useQuery } from "@tanstack/react-query";
import { CallEditPanel } from "@/components/calls/call-edit-panel";
import { CallDownloadButton, capturedFieldsFromDetails, transcriptForExport } from "@/components/calls/call-download-button";
import { useWhiteLabelBranding } from "@/components/white-label/white-label-branding-provider";
import { useCallHistoryWorkflow } from "@/lib/use-call-history-workflow";
import { isActiveCallStatus } from "@/lib/call-history-workflow";
import { leadDetailsApi } from "@/lib/lead-details-api";
import { extendedApi } from "@/lib/extended-api";
import { callStatusLabel, statusPillClass } from "@/lib/status-colors";
import { humanizeOutcome } from "@/lib/call-outcome-label";
import { CallBillingPanel, CallLoadError, CallPartiesPanel, InboundConsentStatePanel, InboundRouteSnapshot, RecordingNotes, TransferLegsPanel } from "@/components/calls/call-panels";
import { CallerGave } from "@/components/calls/caller-gave";
import { VoiceFeedbackRecorder } from "@/components/calls/voice-feedback-recorder";
import { ConversationReviewPanel } from "@/components/calls/conversation-review-panel";
import { LeadDetailsPanel } from "@/components/calls/lead-details-panel";
import { getRecordingCapabilities } from "@/lib/media-permissions";
import { getInboundCapabilities } from "@/lib/inbound-permissions";
import { useEffectivePermissions } from "@/lib/queries/inbound-queries";

// Shared util so call detail agrees with call history + contacts on green/red.
const getStatusStyle = statusPillClass;

function formatDuration(seconds?: number) {
    if (!seconds) return "--";
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}:${secs.toString().padStart(2, "0")}`;
}

function formatTurnTimestamp(ts: string, timeZone?: string) {
    const parsed = Date.parse(ts);
    if (Number.isFinite(parsed)) return formatTimestamp(ts, timeZone).time;
    return ts;
}

interface TranscriptTurn {
    role: string;
    content: string;
    timestamp: string;
}

// Messages shown at a time before the transcript scrolls inside its card.
const TRANSCRIPT_ROWS_DESKTOP = 9;
const TRANSCRIPT_ROWS_MOBILE = 6;
const TRANSCRIPT_MOBILE_BREAKPOINT_PX = 768;
// Matches the `space-y-3` gap between message rows.
const TRANSCRIPT_ROW_GAP_PX = 12;

// Every card sits in a two-column flow from xl (one column below). The browser
// balances the columns by height, so the layout holds whichever optional cards
// are present. Cards never split across a column break, and a slot whose panel
// rendered nothing is empty and hidden so it leaves no gap.
const CARD_SLOT = "mb-6 break-inside-avoid empty:hidden";

export default function CallDetailPage() {
    const { user } = useAuth();
    const params = useParams();
    const router = useRouter();
    const callId = params.id as string;

    const callQuery = useCall(callId);
    const permissions = useEffectivePermissions();
    const transcriptQuery = useCallTranscript(callId, "json");
    const call = callQuery.data ?? null;
    const callEnded = call ? !isActiveCallStatus(call.status) : false;
    const recordingId = call?.recording_id;
    // This must be the dedicated inbound-config identifier returned by the
    // server. Never fall back to the base AI campaign id: they address
    // different resources and would produce a misleading detail/history link.
    const inboundCampaignId = typeof call?.inbound_campaign_id === "string"
        ? call.inbound_campaign_id.trim()
        : "";
    // Same capability the /inbound-campaigns screens gate on. Caller identity
    // (phone/ANI, Called DID) is never gated by this — only the routing and
    // consent detail below it, which is what those screens already protect.
    const canViewInboundDetails = getInboundCapabilities(
        undefined,
        permissions.isSuccess ? permissions.data.permissions : undefined,
    ).canView;
    const transcript = useMemo(() => (transcriptQuery.data?.turns ?? []) as TranscriptTurn[], [transcriptQuery.data?.turns]);
    const error = callQuery.isError ? failedReadMessage(callQuery.error, "Failed to load call details") : "";
    // Notes, lead type and follow-up form: the same saved values the call list edits.
    const effectivePermissions = permissions.isSuccess ? permissions.data.permissions.map((permission) => permission.trim().toLowerCase()) : [];
    const canEditCall = effectivePermissions.includes("calls:create") || effectivePermissions.includes("platform:admin");
    const workflowCalls = useMemo(() => (call ? [call] : []), [call]);
    const workflowSync = useCallHistoryWorkflow(workflowCalls, user?.tenant_id, user?.id);
    const leadDetailsQuery = useQuery({
        queryKey: ["leadDetails", callId], // the same key the Lead details panel reads, so both share one request
        queryFn: () => leadDetailsApi.detailsForCall(callId, call?.campaign_id ?? undefined),
        enabled: Boolean(callId),
    });
    const whiteLabel = useWhiteLabelBranding();
    const downloadBrand = {
        name: whiteLabel?.branding.displayName ?? "Talk-Lee",
        logoSrc: whiteLabel?.branding.logo.src ?? "/favicon.svg",
    };

    const [recordingLoading, setRecordingLoading] = useState(false);
    const [recordingDownloading, setRecordingDownloading] = useState(false);
    const [recordingError, setRecordingError] = useState<string | null>(null);
    const [isPlaying, setIsPlaying] = useState(false);
    const audioRef = useRef<HTMLAudioElement | null>(null);
    const mountedRef = useRef(true);
    const recordingBlobUrlRef = useRef<string | null>(null);
    const playbackAbortRef = useRef<AbortController | null>(null);
    const downloadAbortRef = useRef<AbortController | null>(null);
    const permissionCapabilities = getRecordingCapabilities(permissions.isSuccess ? permissions.data.permissions : undefined);
    const permissionsSettled = permissions.isSuccess || permissions.isError;
    const canPlayMedia = permissionsSettled && permissionCapabilities.canRead;
    const canDownloadMedia = permissionsSettled && permissionCapabilities.canDownload;
    const canPlayMediaRef = useRef(canPlayMedia);

    useEffect(() => {
        canPlayMediaRef.current = canPlayMedia;
    }, [canPlayMedia]);

    useEffect(() => {
        mountedRef.current = true;
        return () => {
            mountedRef.current = false;
            playbackAbortRef.current?.abort();
            downloadAbortRef.current?.abort();
            audioRef.current?.pause();
            if (recordingBlobUrlRef.current) URL.revokeObjectURL(recordingBlobUrlRef.current);
            recordingBlobUrlRef.current = null;
        };
    }, []);

    useEffect(() => {
        if (!canPlayMedia) {
            playbackAbortRef.current?.abort();
        }
        if (!canPlayMedia && recordingBlobUrlRef.current) {
            audioRef.current?.pause();
            URL.revokeObjectURL(recordingBlobUrlRef.current);
            recordingBlobUrlRef.current = null;
            audioRef.current = null;
        }
    }, [canPlayMedia]);

    const loadRecording = useCallback(async (recordingId: string): Promise<string> => {
        if (recordingBlobUrlRef.current) return recordingBlobUrlRef.current;
        setRecordingLoading(true);
        setRecordingError(null);
        const controller = new AbortController();
        playbackAbortRef.current?.abort();
        playbackAbortRef.current = controller;
        try {
            const blob = await extendedApi.fetchRecordingPlaybackBlob(recordingId, controller.signal);
            const url = URL.createObjectURL(blob);
            if (!mountedRef.current || controller.signal.aborted || !canPlayMediaRef.current) {
                URL.revokeObjectURL(url);
                throw new DOMException("Request aborted", "AbortError");
            }
            recordingBlobUrlRef.current = url;
            return url;
        } catch (e) {
            if (mountedRef.current && !controller.signal.aborted) {
                const msg = e instanceof Error ? e.message : "Failed to load recording";
                setRecordingError(msg);
            }
            throw e;
        } finally {
            if (playbackAbortRef.current === controller) playbackAbortRef.current = null;
            if (mountedRef.current) setRecordingLoading(false);
        }
    }, []);

    const handlePlay = useCallback(async () => {
        if (!recordingId || !canPlayMedia) return;
        try {
            const url = await loadRecording(recordingId);
            if (!audioRef.current) {
                audioRef.current = new Audio(url);
                audioRef.current.onended = () => setIsPlaying(false);
                audioRef.current.onpause = () => setIsPlaying(false);
                audioRef.current.onplay = () => setIsPlaying(true);
            }
            if (isPlaying) {
                audioRef.current.pause();
            } else {
                // Re-setting src reloads the audio, so a resume would restart it.
                if (audioRef.current.src !== url) audioRef.current.src = url;
                await audioRef.current.play();
            }
        } catch {
            // error already set in state
        }
    }, [canPlayMedia, isPlaying, loadRecording, recordingId]);

    const handleDownload = useCallback(async () => {
        if (!recordingId || !canDownloadMedia || recordingDownloading) return;
        const controller = new AbortController();
        downloadAbortRef.current?.abort();
        downloadAbortRef.current = controller;
        setRecordingDownloading(true);
        setRecordingError(null);
        let url: string | null = null;
        try {
            const blob = await extendedApi.downloadRecordingBlob(recordingId, controller.signal);
            if (!mountedRef.current || controller.signal.aborted) return;
            url = URL.createObjectURL(blob);
            const a = document.createElement("a");
            a.href = url;
            a.download = `recording-${recordingId}.wav`;
            a.click();
        } catch (error) {
            if (!controller.signal.aborted && mountedRef.current) {
                setRecordingError(error instanceof Error ? error.message : "Failed to download recording");
            }
        } finally {
            if (url) URL.revokeObjectURL(url);
            if (downloadAbortRef.current === controller) downloadAbortRef.current = null;
            if (mountedRef.current) setRecordingDownloading(false);
        }
    }, [canDownloadMedia, recordingDownloading, recordingId]);

    // Cap the message list to the first N rows' real rendered heights (wrapped
    // messages differ in height, so firstRowHeight × N would risk a half-cut
    // row). Only capped once there are more than N messages; otherwise the
    // card just fits its content.
    // Callback ref held in state: the list only mounts once the call has loaded,
    // which can be after the transcript arrived, so the effects below must
    // re-run when the element itself appears.
    const [transcriptList, setTranscriptList] = useState<HTMLDivElement | null>(null);
    const [transcriptMaxHeightPx, setTranscriptMaxHeightPx] = useState<number | null>(null);

    useEffect(() => {
        const list = transcriptList;
        if (!list) return;
        const measure = () => {
            const rows = Array.from(list.children) as HTMLElement[];
            const limit = window.innerWidth >= TRANSCRIPT_MOBILE_BREAKPOINT_PX ? TRANSCRIPT_ROWS_DESKTOP : TRANSCRIPT_ROWS_MOBILE;
            if (rows.length <= limit) {
                setTranscriptMaxHeightPx(null);
                return;
            }
            let sum = 0;
            for (let i = 0; i < limit; i += 1) {
                const h = rows[i].getBoundingClientRect().height;
                if (!Number.isFinite(h) || h <= 0) {
                    // A row couldn't be measured — fall back to no cap rather
                    // than clamp to a broken height.
                    setTranscriptMaxHeightPx(null);
                    return;
                }
                sum += h;
            }
            setTranscriptMaxHeightPx(Math.ceil(sum + TRANSCRIPT_ROW_GAP_PX * (limit - 1)));
        };
        const raf = window.requestAnimationFrame(measure);
        window.addEventListener("resize", measure, { passive: true });
        // Text re-wraps when the container width changes without the window
        // resizing (sidebar toggle), so watch the list and its capped rows too.
        const observer = new ResizeObserver(measure);
        observer.observe(list);
        Array.from(list.children).slice(0, TRANSCRIPT_ROWS_DESKTOP).forEach((row) => observer.observe(row));
        return () => {
            window.cancelAnimationFrame(raf);
            window.removeEventListener("resize", measure);
            observer.disconnect();
        };
    }, [transcriptList, transcript]);

    // Back to the first message when the transcript itself changes.
    useEffect(() => {
        transcriptList?.scrollTo({ top: 0, behavior: "instant" });
    }, [transcriptList, transcript]);

    return (
        <DashboardLayout title="Call Details" description="Transcript, recording, and metadata for this call.">
            <motion.div
                initial={{ opacity: 0, x: -10 }}
                animate={{ opacity: 1, x: 0 }}
                className="mb-6 flex flex-wrap items-center justify-between gap-2 print:hidden"
            >
                <Button variant="ghost" size="sm" onClick={() => router.back()} className="gap-2 px-2">
                    <ArrowLeft className="h-4 w-4" />
                    Back to Call History
                </Button>
                {/* QA F1-24: print this call's details. */}
                {call ? <div data-call-detail-actions className="flex flex-wrap items-start gap-2">
                    <CallDownloadButton
                        call={call}
                        entry={workflowSync.workflow[call.id]}
                        capturedFields={capturedFieldsFromDetails(leadDetailsQuery.data?.details ?? [])}
                        transcript={transcriptForExport(transcript, (ts) => formatTurnTimestamp(ts, user?.account_timezone))}
                        transcriptState={transcriptQuery.isError ? "failed" : transcriptQuery.isLoading ? "loading" : "ready"}
                        summaryText={call.summary}
                        timeZone={user?.account_timezone}
                        accountName={user?.business_name}
                        brand={downloadBrand}
                    />
                    <PrintButton />
                </div> : null}
            </motion.div>

            {callQuery.isLoading ? (
                <LoadingState />
            ) : error ? (
                <CallLoadError message={error} requestId={failedReadRequestId(callQuery.error)} onRetry={() => void callQuery.refetch()} />
            ) : call ? (
                <div className="call-detail-page columns-1 xl:columns-2 gap-6 print:columns-1">
                    {/* Call Info */}
                    <motion.div
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        className={`content-card ${CARD_SLOT}`}
                    >
                        <div className="flex items-center justify-between gap-3 mb-4">
                            <h2 className="text-sm font-semibold text-foreground">Call Details</h2>
                            <div className="flex flex-wrap justify-end gap-2"><span className={`inline-flex items-center gap-1 rounded-full border px-2.5 py-1 text-xs font-semibold ${call.direction === "inbound" ? "border-blue-500/30 bg-blue-500/10 text-blue-700 dark:text-blue-300" : "border-border bg-muted text-muted-foreground"}`}>{call.direction === "inbound" ? <PhoneIncoming className="h-3.5 w-3.5" aria-hidden /> : <PhoneOutgoing className="h-3.5 w-3.5" aria-hidden />}{call.direction === "inbound" ? "Inbound" : "Outbound"}</span><span className={`inline-flex items-center rounded-full px-2.5 py-1 text-xs font-semibold ${getStatusStyle(call.status)}`}>{callStatusLabel(call.status)}</span></div>
                        </div>

                        <div className="space-y-3">
                            <CallPartiesPanel direction={call.direction} phoneNumber={call.phone_number} toNumber={call.to_number} />
                            {call.captured_email !== undefined || call.captured_phone !== undefined ? <CallerGave call={call} variant="tile" /> : null}

                            <div className="group flex items-center gap-3 rounded-2xl border border-border bg-muted/60 p-3 shadow-sm transition-[transform,background-color,border-color,box-shadow] duration-150 ease-out hover:bg-background">
                                <div className="flex h-10 w-10 items-center justify-center rounded-xl bg-background/60 text-foreground transition-colors group-hover:bg-background">
                                    <Clock className="h-5 w-5" />
                                </div>
                                <div className="min-w-0 flex-1">
                                    <div className="text-[11px] font-bold uppercase tracking-wide text-muted-foreground">Duration</div>
                                    <div className="mt-0.5 text-sm font-semibold text-foreground tabular-nums">
                                        {formatDuration(call.duration_seconds)}
                                    </div>
                                </div>
                            </div>

                            {call.outcome ? (
                                <div className="group rounded-2xl border border-border bg-muted/60 p-3 shadow-sm transition-[transform,background-color,border-color,box-shadow] duration-150 ease-out hover:bg-background">
                                    <div className="text-[11px] font-bold uppercase tracking-wide text-muted-foreground">Outcome</div>
                                    <div className="mt-1">
                                        <span className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-semibold ${getStatusStyle(call.outcome)}`}>
                                            {humanizeOutcome(call.outcome)}
                                        </span>
                                    </div>
                                </div>
                            ) : null}

                            <div className="group rounded-2xl border border-border bg-muted/60 p-3 shadow-sm transition-[transform,background-color,border-color,box-shadow] duration-150 ease-out hover:bg-background">
                                <div className="text-[11px] font-bold uppercase tracking-wide text-muted-foreground">Date</div>
                                <time dateTime={call.created_at} title={formatTimestamp(call.created_at, user?.account_timezone).utc} className="mt-1 block text-sm font-semibold text-foreground">{formatTimestamp(call.created_at, user?.account_timezone).label}</time>
                            </div>
                        </div>
                    </motion.div>

                    <div className={CARD_SLOT}>
                        <CallEditPanel
                            call={call}
                            entry={workflowSync.workflow[call.id]}
                            canEdit={canEditCall}
                            busy={workflowSync.busy}
                            failed={workflowSync.failed}
                            onRetry={workflowSync.retry}
                            onWorkflowChange={workflowSync.update}
                            onSaved={() => void callQuery.refetch()}
                        />
                    </div>

                    {/* Transcript */}
                    <motion.div
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ delay: 0.3 }}
                        className={CARD_SLOT}
                    >
                        <div className="content-card">
                            <h2 className="mb-4 flex items-center gap-2 text-sm font-semibold text-foreground">
                                <FileText className="h-5 w-5 text-muted-foreground" aria-hidden />
                                Transcript
                            </h2>
                            {transcriptQuery.isError ? (
                                // A failed load is not an empty transcript. Saying
                                // "none available" for a request that never
                                // returned tells the operator something untrue
                                // about the call.
                                <CallLoadError
                                    message={failedReadMessage(transcriptQuery.error, "Failed to load transcript.")}
                                    requestId={failedReadRequestId(transcriptQuery.error)}
                                    onRetry={() => void transcriptQuery.refetch()}
                                />
                            ) : transcriptQuery.isLoading ? (
                                <LoadingState title="Loading transcript…" />
                            ) : transcript.length === 0 ? (
                                <div className="py-8 text-center text-sm text-muted-foreground">
                                    No transcript available
                                </div>
                            ) : (
                                <div className="rounded-2xl border border-border bg-muted/60 p-4 shadow-sm">
                                    <div
                                        ref={setTranscriptList}
                                        className={`space-y-3${transcriptMaxHeightPx !== null ? " overflow-y-auto overflow-x-hidden overscroll-contain pr-1" : ""}`}
                                        style={transcriptMaxHeightPx !== null ? { maxHeight: transcriptMaxHeightPx } : undefined}
                                    >
                                    {transcript.map((turn, index) => (
                                        <motion.div
                                            key={index}
                                            initial={{ opacity: 0, x: turn.role === "assistant" ? -10 : 10 }}
                                            animate={{ opacity: 1, x: 0 }}
                                            transition={{ delay: 0.4 + index * 0.05 }}
                                            className={`flex gap-3 ${turn.role === "assistant" ? "flex-row" : "flex-row-reverse"}`}
                                        >
                                            <div
                                                className={`flex h-9 min-w-9 shrink-0 items-center justify-center rounded-full border px-2 border-border text-xs font-bold ${turn.role === "assistant" ? "bg-muted/60 text-foreground" : "bg-muted/80 text-foreground"}`}
                                            >
                                                {turn.role === "assistant" ? "Agent" : "Caller"}
                                            </div>
                                            <div
                                                className={`flex-1 max-w-[82%] rounded-2xl border p-4 shadow-sm ${turn.role === "assistant" ? "border-border bg-background" : "border-border bg-muted/60"}`}
                                            >
                                                <p className="text-sm text-foreground">{turn.content}</p>
                                                <p className="mt-2 text-xs text-muted-foreground">
                                                    {formatTurnTimestamp(turn.timestamp, user?.account_timezone)}
                                                </p>
                                            </div>
                                        </motion.div>
                                    ))}
                                    </div>
                                </div>
                            )}
                        </div>
                    </motion.div>

                    {/* A call that has ended with nothing saved says so; a missing card reads as "not loaded yet". */}
                    {!call.summary && callEnded && (
                        <div className={`content-card ${CARD_SLOT}`}>
                            <h2 className="text-sm font-semibold text-foreground mb-4">Summary</h2>
                            <p className="text-sm text-muted-foreground" data-testid="call-summary-missing">No summary available</p>
                        </div>
                    )}
                    {!call.recording_id && callEnded && (
                        <div className={`content-card ${CARD_SLOT}`}>
                            <h2 className="text-sm font-semibold text-foreground mb-4">Recording</h2>
                            <p className="text-sm text-muted-foreground" data-testid="call-recording-missing">No recording for this call.</p>
                        </div>
                    )}

                    {call.summary && (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.1 }}
                            className={`content-card ${CARD_SLOT}`}
                        >
                            <h2 className="text-sm font-semibold text-foreground mb-4">Summary</h2>
                            <div className="rounded-2xl border border-border bg-muted/60 p-4 shadow-sm transition-[transform,background-color,box-shadow] duration-150 ease-out hover:bg-background">
                                <p className="text-sm leading-relaxed text-muted-foreground">{call.summary}</p>
                            </div>
                        </motion.div>
                    )}

                    {call.recording_id && (
                        <motion.div
                            initial={{ opacity: 0, y: 20 }}
                            animate={{ opacity: 1, y: 0 }}
                            transition={{ delay: 0.2 }}
                            className={`content-card ${CARD_SLOT}`}
                        >
                            <h2 className="text-sm font-semibold text-foreground mb-4">Recording</h2>
                            <div className="rounded-2xl border border-border bg-muted/60 p-4 shadow-sm space-y-2">
                                {recordingError && (
                                    <p role="alert" className="text-xs text-destructive mb-2">{recordingError}</p>
                                )}
                                <div className="flex gap-2">
                                    <Button
                                        variant="outline"
                                        className="flex-1 hover:scale-[1.02] hover:shadow-md active:scale-[0.99]"
                                        onClick={handlePlay}
                                        disabled={recordingLoading || !canPlayMedia}
                                    >
                                        {recordingLoading ? (
                                            <Loader2 className="w-4 h-4 animate-spin" />
                                        ) : isPlaying ? (
                                            <Pause className="w-4 h-4" />
                                        ) : (
                                            <Play className="w-4 h-4" />
                                        )}
                                        {isPlaying ? "Pause" : "Play"}
                                    </Button>
                                    {canDownloadMedia ? <Button
                                        variant="outline"
                                        className="flex-1 hover:scale-[1.02] hover:shadow-md active:scale-[0.99]"
                                        onClick={handleDownload}
                                        disabled={recordingDownloading}
                                    >
                                        {recordingDownloading ? (
                                            <Loader2 className="w-4 h-4 animate-spin" />
                                        ) : (
                                            <Download className="w-4 h-4" />
                                        )}
                                        Download
                                    </Button> : null}
                                </div>
                                {!permissionsSettled ? <p className="text-xs text-muted-foreground">Checking media permissions…</p> : !canPlayMedia ? <p className="text-xs text-muted-foreground">You do not have permission to play this recording.</p> : !canDownloadMedia ? <p className="text-xs text-muted-foreground">Playback is allowed; download requires a separate media permission.</p> : null}
                                <RecordingNotes recordingNotice={call.recording_notice} recordingTransferPart={call.recording_transfer_part} />
                            </div>
                        </motion.div>
                    )}

                    {/* Reviewer voice note about the agent's responses. It
                        sits with the recording because the two are always
                        reviewed together — you listen, then you comment. */}
                    <motion.div
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ delay: 0.25 }}
                        className={CARD_SLOT}
                    >
                        <VoiceFeedbackRecorder callId={callId} />
                    </motion.div>

                    {/* Structured review (goals.md §3). Sits with the
                        recording and the voice note because all three are
                        the same act: listen, then say what happened. */}
                    <motion.div
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ delay: 0.3 }}
                        className={CARD_SLOT}
                    >
                        <ConversationReviewPanel callId={callId} />
                    </motion.div>

                    {/* What the agent got OUT of the call, and how much to
                        trust each piece (goals.md §7). Sits beside the
                        review for the same reason the review sits beside
                        the recording: you check a captured value against
                        what was actually said. */}
                    <motion.div
                        initial={{ opacity: 0, y: 20 }}
                        animate={{ opacity: 1, y: 0 }}
                        transition={{ delay: 0.35 }}
                        className={CARD_SLOT}
                    >
                        <LeadDetailsPanel
                            callId={callId}
                            campaignId={call?.campaign_id ?? undefined}
                            leadOutcome={call?.lead_outcome}
                        />
                    </motion.div>

                    <div className={CARD_SLOT}>
                        <CallBillingPanel
                            billingStatus={call.billing_status}
                            billingHoldReason={call.billing_hold_reason}
                            billedDurationSeconds={call.billed_duration_seconds}
                        />
                    </div>

                    <div className={CARD_SLOT}>
                        <TransferLegsPanel legs={call.transfer_legs} />
                    </div>

                    {call.direction === "inbound" ? (
                        <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.08 }} className={CARD_SLOT}>
                            <InboundRouteSnapshot
                                canView={canViewInboundDetails}
                                inboundCampaignId={inboundCampaignId}
                                assignmentId={call.assignment_id}
                                routeId={call.route_id}
                                routeVersion={call.route_version}
                                configVersion={call.config_version}
                                configChecksum={call.config_checksum}
                            />
                        </motion.div>
                    ) : null}

                    {call.direction === "inbound" ? (
                        <motion.div initial={{ opacity: 0, y: 20 }} animate={{ opacity: 1, y: 0 }} transition={{ delay: 0.12 }} className={CARD_SLOT}>
                            <InboundConsentStatePanel
                                canView={canViewInboundDetails}
                                admissionStatus={call.admission_status}
                                consentStatus={call.consent_status}
                                processingStatus={call.processing_status}
                                mediaState={call.media_state}
                                recordingStatus={call.recording_status}
                                transcriptStatus={call.transcript_status}
                                admissionReason={call.admission_reason}
                            />
                        </motion.div>
                    ) : null}
                </div>
            ) : null}
        </DashboardLayout>
    );
}
